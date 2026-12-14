import json
from unittest.mock import MagicMock

import pytest
from mkpipe.models import ConnectionConfig, ReplicationMethod, TableConfig
from mkpipe_extractor_mongodb import MongoDBExtractor, _utc_watermark


def _extractor() -> MongoDBExtractor:
    return MongoDBExtractor(
        ConnectionConfig(
            variant='mongodb',
            host='h',
            port=27017,
            database='db',
            user='u',
            password='p',
        )
    )


def _table(**kwargs) -> TableConfig:
    defaults = dict(
        name='product',
        target_name='raw__product',
        replication_method=ReplicationMethod.INCREMENTAL,
        iterate_column=['createdDate', 'updatedDate'],
        iterate_column_type='datetime',
        tags=[_utc_watermark.TAG],
    )
    defaults.update(kwargs)
    return TableConfig(**defaults)


class _FakeReader:
    def __init__(self, spark):
        self.spark = spark
        self.options = {}
        spark.readers.append(self)

    def option(self, key, value):
        self.options[key] = value
        return self

    def load(self):
        df = MagicMock()
        df.first.return_value = self.spark.row
        return df


class _FakeRead:
    def __init__(self, spark):
        self.spark = spark

    def format(self, fmt):
        assert fmt == 'mongodb'
        return _FakeReader(self.spark)


def _spark(row=None):
    spark = MagicMock()
    spark.readers = []
    spark.row = row
    spark.read = _FakeRead(spark)
    return spark


def _pipeline(reader):
    return json.loads(reader.options.get('aggregation.pipeline', '[]'))


def test_first_match_has_typed_and_widened_string_bounds_before_custom_stages():
    lower = '2019-12-30T13:36:50.171-05:00'
    custom_stages = [{'$match': {'active': True}}]

    stages, names = _utc_watermark.build_pipeline(
        ['createdDate', 'updatedDate'], custom_stages, lower, None
    )

    expected_date = {'$gte': {'$date': '2019-12-30T18:36:50.171Z'}}
    expected_string = {'$gte': '2019-12-29T18:36:50'}
    assert stages[0] == {
        '$match': {
            '$or': [
                {'createdDate': expected_date},
                {'createdDate': expected_string},
                {'updatedDate': expected_date},
                {'updatedDate': expected_string},
            ]
        }
    }
    assert stages[1] == custom_stages[0]
    assert stages[-1] == {
        '$match': {
            '$or': [
                {name: {'$gte': {'$date': '2019-12-30T18:36:50.171Z'}}}
                for name in names
            ]
        }
    }
    conversion = stages[-2]['$addFields'][names[0]]['$convert']
    assert conversion['to'] == 'date'
    assert 'onError' not in conversion


def test_static_upper_bound_is_half_open_and_does_not_reuse_last_point():
    spark = _spark(
        row={
            '__mkpipe_utc_watermark_0': 1577836800000,
            '__mkpipe_utc_watermark_1': 1577836800000,
        }
    )
    table = _table(filter_upper_bound='2020-01-02T00:00:00.000+00:00')

    result = _extractor().extract(table, spark, last_point='2019-01-01T00:00:00.000Z')

    watermark, _ = spark.readers
    first_match = _pipeline(watermark)[0]['$match']['$or']
    assert first_match[0] == {
        'createdDate': {'$lt': {'$date': '2020-01-02T00:00:00.000Z'}}
    }
    assert first_match[1] == {
        'createdDate': {'$lt': '2020-01-03T00:00:00'}
    }
    assert all(
        '$gte' not in bounds for field in first_match for bounds in field.values()
    )
    # Another iterate field can exceed the upper bound on a matched document.
    upper_date = {'$date': '2020-01-02T00:00:00.000Z'}
    assert _pipeline(watermark)[-1] == {
        '$group': {
            '_id': None,
            '__mkpipe_utc_watermark_0': {
                '$max': {
                    '$cond': [
                        {'$lt': ['$__mkpipe_utc_watermark_0', upper_date]},
                        {'$toLong': '$__mkpipe_utc_watermark_0'},
                        None,
                    ]
                }
            },
            '__mkpipe_utc_watermark_1': {
                '$max': {
                    '$cond': [
                        {'$lt': ['$__mkpipe_utc_watermark_1', upper_date]},
                        {'$toLong': '$__mkpipe_utc_watermark_1'},
                        None,
                    ]
                }
            },
        }
    }
    assert result.write_mode == 'append'


def test_watermark_and_data_reads_share_pipeline_and_hide_temporary_fields():
    spark = _spark(
        row={
            '__mkpipe_utc_watermark_0': 1577836800000,
            '__mkpipe_utc_watermark_1': 1577934245678,
        }
    )
    table = _table(custom_query='[{"$match": {"active": true}}]')

    result = _extractor().extract(table, spark)

    watermark_reader, data_reader = spark.readers
    watermark_pipeline = _pipeline(watermark_reader)
    data_pipeline = _pipeline(data_reader)
    names = ['__mkpipe_utc_watermark_0', '__mkpipe_utc_watermark_1']
    assert watermark_pipeline[:-1] == data_pipeline[:-1]
    assert watermark_pipeline[-1] == _utc_watermark.watermark_group(names)
    assert data_pipeline[-1] == {'$project': dict.fromkeys(names, 0)}
    assert watermark_reader.options['partitioner'].endswith('SinglePartitionPartitioner')
    assert all('_mk_t' not in reader.options.get('aggregation.pipeline', '') for reader in spark.readers)
    assert result.last_point_value == '2020-01-02 03:04:05.678+00:00'
    assert result.write_mode == 'overwrite'


def test_empty_append_preserves_previous_watermark():
    previous = '2020-01-02T03:04:05.678+00:00'
    spark = _spark(row=None)

    result = _extractor().extract(_table(), spark, last_point=previous)

    assert result.df is None
    assert result.write_mode == 'append'
    assert result.last_point_value == previous
    assert len(spark.readers) == 1


def test_first_incremental_load_does_not_filter_by_timestamp():
    spark = _spark(
        row={
            '__mkpipe_utc_watermark_0': 1577836800000,
            '__mkpipe_utc_watermark_1': None,
        }
    )

    _extractor().extract(_table(), spark, last_point=None)

    watermark_reader, _ = spark.readers
    assert _pipeline(watermark_reader)[0].get('$addFields') is not None


def test_full_replication_does_not_activate_tagged_watermark():
    spark = _spark()

    _extractor().extract(
        _table(replication_method=ReplicationMethod.FULL), spark, last_point=None
    )

    assert len(spark.readers) == 1
    assert _pipeline(spark.readers[0]) == []


@pytest.mark.parametrize(
    ('field', 'value'),
    [
        ('filter_lower_bound', 'not-a-date'),
        ('filter_lower_bound', '2020-01-01T00:00:00.000'),
        ('filter_upper_bound', '2020-01-01T00:00:00.000001+00:00'),
    ],
)
def test_invalid_bounds_fail_before_query(field, value):
    spark = _spark()

    with pytest.raises(ValueError):
        _extractor().extract(_table(**{field: value}), spark)

    assert not spark.readers


@pytest.mark.parametrize(
    ('mode', 'tags', 'utc'),
    [
        (True, [], True),
        (False, [_utc_watermark.TAG], False),
        (None, [], False),
    ],
)
def test_table_watermark_mode_takes_precedence(mode, tags, utc):
    spark = _spark()
    options = {} if mode is None else {'mongodb_utc_watermark_mode': mode}
    table = _table(tags=tags, **options)
    extractor = _extractor()
    if not utc:
        # Isolate the legacy source-type probe; its behavior is covered separately.
        extractor._date_columns = MagicMock(return_value=set())

    extractor.extract(table, spark, last_point='2020-01-02T03:04:05.678+00:00')
    pipeline = _pipeline(spark.readers[0])
    assert any('$addFields' in stage for stage in pipeline) is utc
