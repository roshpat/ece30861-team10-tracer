import json
from datetime import date, datetime, timezone
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]
ORIGINAL = json.loads((ROOT / 'contracts/phase2-original.json').read_text())


class APIError(Exception):
    def __init__(self, status, error, message, field=None, source=None):
        self.status = status
        self.body = {'message': message}
        if source:
            self.body['source'] = source
        else:
            self.body['error'] = error
            if field:
                self.body['field'] = field


def fail(field, message):
    raise APIError(400, 'VALIDATION_ERROR', message, field)


def decode(raw):
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        fail('body', 'Body must be valid JSON')
    if not isinstance(data, dict):
        fail('body', 'Body must be a JSON object')
    return data


def field_path(path):
    out = ''
    for part in path:
        out += f'[{part}]' if isinstance(part, int) else ('.' if out else '') + str(part)
    return out or 'body'


def validate(name, data):
    schema = dict(ORIGINAL, **{'$ref': f'#/components/schemas/{name}'})
    errors = sorted(Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(data),
                    key=lambda e: (len(e.absolute_path), str(list(e.absolute_path))))
    if errors:
        err = errors[0]
        field = field_path(err.absolute_path)
        if err.validator == 'required':
            missing = next(k for k in err.validator_value if k not in err.instance)
            field = missing if field == 'body' else field + '.' + missing
        fail(field, err.message)
    return data


def utcnow():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def timestamp(value, field):
    if not isinstance(value, str):
        fail(field, 'Must be an ISO-8601 timestamp')
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None or parsed.utcoffset().total_seconds() != 0:
            raise ValueError
        return parsed
    except ValueError:
        fail(field, 'Must be an ISO-8601 UTC timestamp')


def day(value):
    return date.fromisoformat(value)
