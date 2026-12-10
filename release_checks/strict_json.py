import json


def _reject_constant(_: str) -> None:
    raise ValueError("Invalid JSON numeric constant")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object key")
        result[key] = value
    return result


def load_json(data: bytes | bytearray):
    return json.loads(
        data, parse_constant=_reject_constant, object_pairs_hook=_unique_object
    )
