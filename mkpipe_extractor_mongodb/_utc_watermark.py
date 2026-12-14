from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

TAG = 'mongodb_utc_watermark'
_OFFSET_MARGIN = timedelta(days=1)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _parse(value: Optional[str]) -> Optional[datetime]:
    if value is None:
        return None
    point = datetime.fromisoformat(value.strip())
    if point.utcoffset() is None or point.microsecond % 1000:
        raise ValueError('MongoDB UTC watermark bounds need an explicit offset and millisecond precision')
    return point.astimezone(timezone.utc)


def _date(value: datetime) -> dict:
    return {'$date': value.isoformat(timespec='milliseconds').replace('+00:00', 'Z')}


def _bounds(lower, upper) -> dict:
    return {key: value for key, value in (('$gte', lower), ('$lt', upper)) if value is not None}


def build_pipeline(
    columns: list[str],
    custom_stages: list,
    lower: Optional[str],
    upper: Optional[str],
) -> tuple[list, list[str]]:
    start, end = _parse(lower), _parse(upper)
    if start is not None and end is not None and start >= end:
        raise ValueError('MongoDB UTC watermark lower bound must precede upper bound')
    names = [f'__mkpipe_utc_watermark_{i}' for i in range(len(columns))]
    stages = []
    date_bounds = _bounds(
        _date(start) if start is not None else None,
        _date(end) if end is not None else None,
    )
    if date_bounds:
        # The first match is used for index scans and connector partition planning.
        strings = _bounds(
            (start - _OFFSET_MARGIN).strftime('%Y-%m-%dT%H:%M:%S')
            if start is not None
            else None,
            (end + _OFFSET_MARGIN).strftime('%Y-%m-%dT%H:%M:%S')
            if end is not None
            else None,
        )
        stages.append(
            {
                '$match': {
                    '$or': [
                        {column: bounds}
                        for column in columns
                        for bounds in (date_bounds, strings)
                    ]
                }
            }
        )
    stages.extend(custom_stages)
    stages.append(
        {
            '$addFields': {
                name: {
                    '$convert': {
                        'input': {
                            '$cond': [
                                {
                                    '$in': [
                                        {'$type': f'${column}'},
                                        ['date', 'string', 'null', 'missing'],
                                    ]
                                },
                                f'${column}',
                                {'$literal': 'invalid BSON type for MongoDB UTC watermark'},
                            ]
                        },
                        'to': 'date',
                    }
                }
                for column, name in zip(columns, names)
            }
        }
    )
    if date_bounds:
        stages.append({'$match': {'$or': [{name: date_bounds} for name in names]}})
    return stages, names


def watermark_group(names: list[str], upper: Optional[str] = None) -> dict:
    end = _parse(upper)
    return {
        '$group': {
            '_id': None,
            **{
                name: {
                    '$max': (
                        {
                            '$cond': [
                                {'$lt': [f'${name}', _date(end)]},
                                {'$toLong': f'${name}'},
                                None,
                            ]
                        }
                        if end is not None
                        else {'$toLong': f'${name}'}
                    )
                }
                for name in names
            },
        }
    }


def format_watermark(row, names: list[str]) -> Optional[str]:
    if row is None:
        return None
    values = [row[name] for name in names if row[name] is not None]
    if not values:
        return None
    value = _EPOCH + timedelta(milliseconds=max(values))
    return value.isoformat(sep=' ', timespec='milliseconds')
