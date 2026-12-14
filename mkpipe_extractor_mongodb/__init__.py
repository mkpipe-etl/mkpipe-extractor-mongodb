import re
import json
from typing import Optional
from urllib.parse import parse_qs, urlparse

from mkpipe.spark.base import BaseExtractor
from mkpipe.models import ConnectionConfig, ExtractResult, TableConfig
from mkpipe.utils import get_logger

from . import _utc_watermark

JAR_PACKAGES = ['org.mongodb.spark:mongo-spark-connector_2.13:10.5.0']

logger = get_logger(__name__)

_JVM_TLS_CONFIGURED = False


def _is_tls_insecure(uri: str) -> bool:
    """Check if the MongoDB URI requests insecure TLS."""
    try:
        parsed = urlparse(uri)
        params = parse_qs(parsed.query)
        for key in ('tlsInsecure', 'tlsAllowInvalidCertificates'):
            values = params.get(key, [])
            if any(v.lower() in ('true', '1') for v in values):
                return True
    except Exception:
        logger.debug('Failed to parse MongoDB URI for TLS flags, falling back to substring match')
        uri_lower = uri.lower()
        return 'tlsinsecure=true' in uri_lower or 'tlsallowinvalidcertificates=true' in uri_lower

    return False


def _configure_jvm_tls_insecure(spark) -> None:
    """Install a trust-all SSLContext as the JVM default.

    The MongoDB Spark Connector delegates TLS to the JVM default
    ``SSLContext``.  Even when ``tlsInsecure=true`` is present in the
    connection URI, the connector still uses the JVM default trust
    manager which triggers PKIX errors for self-signed or untrusted
    certificates.

    This calls ``com.mkpipe.ssl.TrustAllManager.install()`` — a small
    helper class bundled in ``mkpipe-tls-helper.jar`` — which replaces
    the JVM-wide default ``SSLContext`` with one that accepts all
    certificates.

    .. warning::
        This affects **all** TLS connections in the JVM, not just MongoDB.
    """
    global _JVM_TLS_CONFIGURED  # noqa: PLW0603
    if _JVM_TLS_CONFIGURED:
        return

    try:
        jvm = spark.sparkContext._jvm
        jvm.com.mkpipe.ssl.TrustAllManager.install()
    except Exception as exc:
        raise RuntimeError(
            'Failed to install trust-all SSLContext. '
            'Ensure mkpipe-tls-helper.jar is on the Spark classpath.'
        ) from exc

    _JVM_TLS_CONFIGURED = True
    logger.warning(
        'Installed trust-all SSLContext — all JVM TLS connections '
        'will skip certificate validation'
    )


class MongoDBExtractor(BaseExtractor, variant='mongodb'):
    def __init__(self, connection: ConnectionConfig):
        self.connection = connection
        self.mongo_uri = connection.mongo_uri or (
            f'mongodb://{connection.user}:{connection.password}'
            f'@{connection.host}:{connection.port or 27017}/{connection.database}'
        )
        self.database = connection.database
        self._bson_types = {}

    def _make_reader(
        self,
        spark,
        table: TableConfig,
        pipeline_stages: Optional[list] = None,
        single_partition: bool = False,
    ):
        reader = (
            spark.read.format('mongodb')
            .option('connection.uri', self.mongo_uri)
            .option('database', self.database)
            .option('collection', table.name)
        )
        for key, value in self.connection.extra.items():
            reader = reader.option(key, str(value))
        if single_partition:
            reader = reader.option(
                'partitioner',
                'com.mongodb.spark.sql.connector.read.partitioner.SinglePartitionPartitioner',
            )
        elif table.partitioner:
            reader = reader.option('partitioner', table.partitioner)
            for key, value in table.partitioner_options.items():
                reader = reader.option(f'partitioner.options.{key}', str(value))
        if pipeline_stages:
            reader = reader.option('aggregation.pipeline', json.dumps(pipeline_stages))
        return reader


    def _bson_type(self, spark, table: TableConfig, column: str) -> Optional[str]:
        """Stored BSON type of *column*, from one non-null sample document.

        ``iterate_column_type`` is a config hint, not the stored type: the same
        logical datetime can live in MongoDB as a BSON Date or as a string.
        """
        cache_key = (table.target_name, column)
        if cache_key in self._bson_types:
            return self._bson_types[cache_key]
        stages = [
            {'$match': {column: {'$ne': None}}},
            {'$limit': 1},
            {'$project': {'_id': 0, '_mk_t': {'$type': f'${column}'}}},
        ]
        row = (
            self._make_reader(spark, table, stages, single_partition=True)
            .load()
            .first()
        )
        bson_type = row['_mk_t'] if row is not None else None
        self._bson_types[cache_key] = bson_type
        return bson_type

    def _date_columns(self, spark, table: TableConfig) -> set:
        """Iterate columns actually stored as BSON Date in the source."""
        if table.iterate_column_type != 'datetime':
            return set()
        return {
            column
            for column in table.iterate_columns
            if self._bson_type(spark, table, column) == 'date'
        }

    def _watermark_match_value(self, value, date_column: bool):
        """Render a watermark as an extended-JSON date for BSON date fields."""
        if not date_column or not value:
            return value
        text = str(value).strip().replace(' ', 'T', 1)
        if not re.search(r'T\d{2}:\d{2}', text):
            return value
        if text.endswith('+00'):
            text = text[:-3] + 'Z'
        elif not re.search(r'(?:Z|[+-]\d{2}(?::?\d{2})?)$', text):
            text += 'Z'
        return {'$date': text}

    def _range_conditions(self, table: TableConfig, last_point: Optional[str], date_column: bool) -> dict:
        """$gte/$lt conditions for one iterate column."""
        if table.filter_lower_bound is not None or table.filter_upper_bound is not None:
            conditions = {}
            if table.filter_lower_bound is not None:
                conditions['$gte'] = table.filter_lower_bound
            if table.filter_upper_bound is not None:
                conditions['$lt'] = table.filter_upper_bound
            return conditions
        return {'$gte': self._watermark_match_value(last_point, date_column)}

    def _watermark(self, spark, table: TableConfig, base_stages: list) -> Optional[str]:
        """Resolve max(iterate_column) server-side over the same filter as extraction.

        Single partition, single row — a tiny index-backed aggregation instead
        of a Spark-side agg over the full extraction df.
        """
        date_columns = self._date_columns(spark, table)
        group_stage = {
            '$group': {
                '_id': None,
                **{
                    f'_mk_m{i}': (
                        {'$max': {'$toLong': f'${c}'}}
                        if c in date_columns
                        else {'$max': f'${c}'}
                    )
                    for i, c in enumerate(table.iterate_columns)
                },
            }
        }
        row = (
            self._make_reader(spark, table, base_stages + [group_stage], single_partition=True)
            .load()
            .first()
        )
        if row is None:
            return None
        values = []
        for i, column in enumerate(table.iterate_columns):
            value = row[f'_mk_m{i}']
            if value is None:
                continue
            if column in date_columns and isinstance(value, (int, float)):
                # $toLong returns epoch milliseconds; the watermark contract
                # uses epoch microseconds.
                value = int(value) * 1000
            values.append(value)
        if not values:
            return None
        return self.format_watermark(max(values), table, spark)

    def detect_tz_aware(self, table, spark) -> bool:
        """True only when every iterate column is stored as a BSON Date."""
        columns = table.iterate_columns
        if not columns:
            return False
        return len(self._date_columns(spark, table)) == len(columns)

    def extract(self, table: TableConfig, spark, last_point: Optional[str] = None) -> ExtractResult:
        if _is_tls_insecure(self.mongo_uri):
            _configure_jvm_tls_insecure(spark)

        logger.info({
            'table': table.target_name,
            'status': 'extracting',
            'replication_method': table.replication_method.value,
        })

        pipeline_stages = json.loads(table.custom_query) if table.custom_query else []
        is_incremental = table.replication_method.value == 'incremental' and table.iterate_column
        has_static_bounds = table.filter_lower_bound is not None or table.filter_upper_bound is not None
        columns = table.iterate_columns
        is_multi = table.is_multi_iterate_column
        utc_watermark_enabled = (
            table.mongodb_utc_watermark_mode
            if 'mongodb_utc_watermark_mode' in table.model_fields_set
            else _utc_watermark.TAG in table.tags
        )
        use_utc_watermark = (
            is_incremental
            and table.iterate_column_type == 'datetime'
            and utc_watermark_enabled
        )
        date_columns = (
            self._date_columns(spark, table)
            if is_incremental and not use_utc_watermark
            else set()
        )

        if use_utc_watermark:
            lower = table.filter_lower_bound if has_static_bounds else last_point
            upper = table.filter_upper_bound
            pipeline_stages, watermark_names = _utc_watermark.build_pipeline(
                columns, pipeline_stages, lower, upper
            )
            write_mode = 'append' if has_static_bounds or last_point else 'overwrite'
        elif is_incremental and (has_static_bounds or last_point):
            # The connector serializes the pipeline to JSON, so a Python
            # datetime cannot be used directly. Extended JSON ($date) is the
            # canonical form for BSON date fields; plain string or numeric
            # watermarks stay as-is.
            if is_multi:
                incremental_stage = {'$match': {'$or': [
                    {
                        column: self._range_conditions(
                            table, last_point, column in date_columns
                        )
                    }
                    for column in columns
                ]}}
            else:
                incremental_stage = {'$match': {
                    columns[0]: self._range_conditions(
                        table, last_point, columns[0] in date_columns
                    )
                }}
            # Prepend (not append): the connector's partitioner counts documents
            # using only the FIRST $match stage (PartitionerHelper.matchQuery).
            # Putting the incremental date range first keeps partition planning
            # proportional to the delta instead of the full collection.
            pipeline_stages = [incremental_stage] + pipeline_stages
            write_mode = 'append'
        else:
            write_mode = 'overwrite'

        last_point_value = None
        if use_utc_watermark:
            row = (
                self._make_reader(
                    spark,
                    table,
                    pipeline_stages
                    + [_utc_watermark.watermark_group(watermark_names, upper)],
                    single_partition=True,
                )
                .load()
                .first()
            )
            last_point_value = _utc_watermark.format_watermark(row, watermark_names)
            if last_point_value is None:
                if write_mode == 'overwrite':
                    logger.info(
                        {'table': table.target_name, 'status': 'empty_source_initial_load'}
                    )
                else:
                    logger.info({'table': table.target_name, 'status': 'no_new_data'})
                    return ExtractResult(
                        df=None,
                        write_mode=write_mode,
                        last_point_value=last_point,
                    )
        elif is_incremental:
            last_point_value = self._watermark(spark, table, pipeline_stages)
            if last_point_value is None:
                if write_mode == 'overwrite':
                    logger.info({'table': table.target_name, 'status': 'empty_source_initial_load'})
                else:
                    logger.info({'table': table.target_name, 'status': 'no_new_data'})
                    return ExtractResult(df=None, write_mode=write_mode)

        if use_utc_watermark:
            data_stages = pipeline_stages + [
                {'$project': dict.fromkeys(watermark_names, 0)}
            ]
            df = self._make_reader(spark, table, data_stages).load()
        else:
            df = self._make_reader(spark, table, pipeline_stages).load()

        logger.info({
            'table': table.target_name,
            'status': 'extracted',
            'write_mode': write_mode,
        })

        return ExtractResult(df=df, write_mode=write_mode, last_point_value=last_point_value)
