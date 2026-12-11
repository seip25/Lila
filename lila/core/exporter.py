"""Lila Framework CSV & JSONL Data Exporter (in-memory and streaming).

Zero-dependency exporter with:
- formula-injection protection (including leading whitespace / newline cells),
- optional UTF-8 BOM so Excel opens Spanish/Chinese/Portuguese text cleanly,
- safe Content-Disposition filenames,
- low-memory streaming CSV and JSONL responses for large datasets.
"""

from __future__ import annotations

import csv
import inspect
import io
from typing import Any, AsyncIterable, Dict, Iterable, List, Optional, Union

from pydantic import BaseModel

from lila.core.responses import LilaResponseMixin, Response, StreamingResponse, orjson_dumps

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _safe_cell(value: Any) -> Any:
    if not isinstance(value, str) or not value:
        return value
    stripped = value.lstrip(" \t\r\n")
    if stripped.startswith(_FORMULA_PREFIXES) or value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    if "\n" in value:
        lines = value.split("\n")
        if any(line.lstrip(" \t\r").startswith(_FORMULA_PREFIXES) for line in lines[1:]):
            return "'" + value
    return value


def _safe_filename(filename: str, default: str = "export.csv") -> str:
    name = str(filename or default).strip().replace("\r", "").replace("\n", "")
    name = name.replace('"', "").replace("\\", "").replace("/", "")
    return name or default


def _row_to_dict(item: Any) -> Optional[dict]:
    if isinstance(item, BaseModel):
        return item.model_dump()
    if isinstance(item, dict):
        return item
    if hasattr(item, "to_dict"):
        return item.to_dict()
    return None


class CSVResponse(LilaResponseMixin, Response):
    media_type = "text/csv; charset=utf-8"

    def __init__(
        self,
        content: str,
        filename: str = "export.csv",
        status_code: int = 200,
        headers: Optional[dict] = None,
        bom: bool = True,
    ):
        hdrs = dict(headers or {})
        hdrs["Content-Disposition"] = f'attachment; filename="{_safe_filename(filename)}"'
        if bom:
            hdrs["Content-Type"] = "text/csv; charset=utf-8"
            content = "\ufeff" + content
        super().__init__(
            content=content, status_code=status_code, headers=hdrs, media_type=self.media_type
        )


class Exporter:
    """Serializes Python data structures to CSV / JSONL (in-memory or streaming)."""

    @staticmethod
    def to_csv_string(
        data: List[Union[Dict[str, Any], BaseModel, Any]],
        headers: Optional[List[str]] = None,
        delimiter: str = ",",
    ) -> str:
        output = io.StringIO()
        if not data:
            if headers:
                writer = csv.writer(output, delimiter=delimiter)
                writer.writerow(headers)
                return output.getvalue()
            return ""

        first_item = data[0]

        def _write_rows(rows: List[dict], fieldnames: List[str]) -> None:
            writer = csv.DictWriter(
                output, fieldnames=fieldnames, delimiter=delimiter, extrasaction="ignore"
            )
            writer.writeheader()
            for row in rows:
                writer.writerow({key: _safe_cell(row.get(key)) for key in fieldnames})

        if isinstance(first_item, BaseModel):
            dict_data = [item.model_dump() for item in data]
            _write_rows(dict_data, headers or list(dict_data[0].keys()))

        elif isinstance(first_item, dict):
            _write_rows(data, headers or list(first_item.keys()))

        elif hasattr(first_item, "to_dict"):
            dict_data = [item.to_dict() for item in data]
            _write_rows(dict_data, headers or list(dict_data[0].keys()))

        elif isinstance(first_item, (list, tuple)):
            writer = csv.writer(output, delimiter=delimiter)
            if headers:
                writer.writerow(headers)
            writer.writerows([[_safe_cell(cell) for cell in row] for row in data])

        else:
            writer = csv.writer(output, delimiter=delimiter)
            if headers:
                writer.writerow(headers)
            for item in data:
                writer.writerow([_safe_cell(str(item))])

        return output.getvalue()

    @classmethod
    def to_csv_response(
        cls,
        data: List[Any],
        filename: str = "export.csv",
        headers: Optional[List[str]] = None,
        delimiter: str = ",",
        bom: bool = True,
    ) -> CSVResponse:
        content = cls.to_csv_string(data, headers=headers, delimiter=delimiter)
        return CSVResponse(content=content, filename=filename, bom=bom)

    @classmethod
    def stream_csv(
        cls,
        rows: Union[Iterable[Any], AsyncIterable[Any]],
        filename: str = "export.csv",
        headers: Optional[List[str]] = None,
        delimiter: str = ",",
        bom: bool = True,
    ) -> StreamingResponse:
        """Streams CSV rows without loading the full dataset into memory."""

        def _encode_row(values: List[Any]) -> bytes:
            buf = io.StringIO()
            csv.writer(buf, delimiter=delimiter).writerow(values)
            return buf.getvalue().encode("utf-8")

        async def _iter():
            fieldnames: Optional[List[str]] = list(headers) if headers else None
            header_emitted = False
            if bom:
                yield "\ufeff".encode("utf-8")
            if fieldnames is not None:
                yield _encode_row(fieldnames)
                header_emitted = True

            async def _handle(item: Any) -> Optional[bytes]:
                nonlocal fieldnames, header_emitted
                as_dict = _row_to_dict(item)
                if as_dict is not None:
                    if fieldnames is None:
                        fieldnames = list(as_dict.keys())
                    chunk = b""
                    if not header_emitted:
                        chunk += _encode_row(fieldnames)
                        header_emitted = True
                    chunk += _encode_row([_safe_cell(as_dict.get(k)) for k in fieldnames])
                    return chunk
                if isinstance(item, (list, tuple)):
                    return _encode_row([_safe_cell(c) for c in item])
                return _encode_row([_safe_cell(str(item))])

            if hasattr(rows, "__aiter__"):
                async for item in rows:
                    out = await _handle(item)
                    if out:
                        yield out
            else:
                for item in rows:
                    out = await _handle(item)
                    if out:
                        yield out

        hdrs = {
            "Content-Disposition": f'attachment; filename="{_safe_filename(filename)}"',
            "Cache-Control": "no-store",
        }
        return StreamingResponse(_iter(), media_type="text/csv; charset=utf-8", headers=hdrs)

    @classmethod
    def stream_jsonl(
        cls,
        rows: Union[Iterable[Any], AsyncIterable[Any]],
        filename: str = "export.jsonl",
    ) -> StreamingResponse:
        """Streams newline-delimited JSON (NDJSON/JSONL) for large exports."""

        async def _iter():
            if hasattr(rows, "__aiter__"):
                async for item in rows:
                    as_dict = _row_to_dict(item)
                    yield orjson_dumps(as_dict if as_dict is not None else item) + b"\n"
            else:
                for item in rows:
                    as_dict = _row_to_dict(item)
                    yield orjson_dumps(as_dict if as_dict is not None else item) + b"\n"

        hdrs = {
            "Content-Disposition": f'attachment; filename="{_safe_filename(filename, "export.jsonl")}"',
            "Cache-Control": "no-store",
        }
        return StreamingResponse(_iter(), media_type="application/x-ndjson; charset=utf-8", headers=hdrs)
