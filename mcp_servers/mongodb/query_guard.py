"""MongoDB 唯讀查詢、聚合管線與名稱安全守衛（Strategy Pattern）。"""

import importlib
import json
import re
from datetime import datetime
from typing import Any

from mcp_servers._shared import CONSTANTS, t, validate_positive_int

_OBJECT_ID_HEX_RE = re.compile(r"^[0-9a-fA-F]{24}$")
_COLL_NAME_RE = re.compile(r"^[a-zA-Z0-9_.\-]+$")
_DB_ILLEGAL_CHARS = set('/\\." $*<>:|?\x00')


class MongoQueryGuard:
    """強制執行 MongoDB 唯讀查詢與聚合管線白名單、防 JS 注入與防 DoS 限制。"""

    SYSTEM_DATABASES: frozenset[str] = frozenset({"admin", "local", "config"})
    ALLOWED_AGGREGATE_STAGES: frozenset[str] = frozenset(
        {
            "$match",
            "$project",
            "$group",
            "$sort",
            "$limit",
            "$skip",
            "$unwind",
            "$count",
            "$facet",
            "$bucket",
            "$bucketAuto",
            "$addFields",
            "$set",
            "$unset",
            "$lookup",
            "$unionWith",
            "$graphLookup",
            "$sortByCount",
            "$sample",
            "$replaceRoot",
            "$replaceWith",
            "$redact",
            "$densify",
            "$fill",
            "$setWindowFields",
            "$geoNear",
        }
    )
    FORBIDDEN_OPERATORS: frozenset[str] = frozenset(
        {
            "$where",
            "$function",
            "$accumulator",
            "$code",
        }
    )
    FORBIDDEN_STAGES: frozenset[str] = frozenset(
        {
            "$out",
            "$merge",
            "$changeStream",
            "$currentOp",
            "$collStats",
            "$indexStats",
            "$listLocalSessions",
            "$listSessions",
            "$planCacheStats",
            "$search",
            "$vectorSearch",
        }
    )

    def validate_database_name(self, name: str, field_name: str = "database") -> str:
        clean = (name or "").strip()
        if not clean or clean.startswith("-") or any(ch in _DB_ILLEGAL_CHARS for ch in clean):
            raise ValueError(t("mongodb_mcp.invalid_database", field_name=field_name))
        return clean

    def validate_collection_name(self, name: str, field_name: str = "collection") -> str:
        clean = (name or "").strip()
        if (
            not clean
            or clean.startswith("-")
            or "\x00" in clean
            or "$" in clean
            or clean.lower().startswith("system.")
            or not _COLL_NAME_RE.match(clean)
        ):
            raise ValueError(t("mongodb_mcp.invalid_collection", field_name=field_name))
        return clean

    def parse_json_object(self, raw: str, field_name: str, *, allow_empty: bool = False) -> dict[str, Any]:
        text = (raw or "").strip()
        if not text:
            if allow_empty:
                return {}
            raise ValueError(t("mongodb_mcp.guard_json_empty", field=field_name))
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(t("mongodb_mcp.guard_invalid_json", field=field_name, error=str(exc))) from exc
        if not isinstance(parsed, dict):
            raise ValueError(t("mongodb_mcp.guard_expect_json_object", field=field_name))
        return parsed

    def parse_json_array(self, raw: str, field_name: str) -> list[Any]:
        text = (raw or "").strip()
        if not text:
            raise ValueError(t("mongodb_mcp.guard_json_empty", field=field_name))
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(t("mongodb_mcp.guard_invalid_json", field=field_name, error=str(exc))) from exc
        if not isinstance(parsed, list):
            raise ValueError(t("mongodb_mcp.guard_expect_json_array", field=field_name))
        return parsed

    def _walk_and_validate_expr(self, obj: Any, *, depth: int = 0) -> None:
        if depth > CONSTANTS.mongodb_max_query_depth:
            raise ValueError(t("mongodb_mcp.guard_depth_exceeded", max_depth=CONSTANTS.mongodb_max_query_depth))
        if isinstance(obj, dict):
            for key, val in obj.items():
                key_str = str(key)
                if key_str.lower() in self.FORBIDDEN_OPERATORS:
                    raise ValueError(t("mongodb_mcp.guard_forbidden_operator", op=key_str))
                if key_str == "$regex" and isinstance(val, str) and len(val) > CONSTANTS.mongodb_max_regex_length:
                    raise ValueError(t("mongodb_mcp.guard_regex_too_long", max_len=CONSTANTS.mongodb_max_regex_length))
                self._walk_and_validate_expr(val, depth=depth + 1)
        elif isinstance(obj, list):
            for item in obj:
                self._walk_and_validate_expr(item, depth=depth + 1)

    def convert_safe_extended_json(self, obj: Any) -> Any:
        """僅將安全 Extended JSON（$oid / $date / $numberDecimal）轉換為對應型別。"""
        if isinstance(obj, dict):
            if len(obj) == 1:
                if "$oid" in obj and isinstance(obj["$oid"], str):
                    oid_str = obj["$oid"].strip()
                    if not _OBJECT_ID_HEX_RE.match(oid_str):
                        raise ValueError(t("mongodb_mcp.guard_invalid_oid"))
                    try:
                        bson_oid = importlib.import_module("bson.objectid")
                        return bson_oid.ObjectId(oid_str)
                    except ImportError:
                        return oid_str
                if "$date" in obj and isinstance(obj["$date"], str):
                    iso_str = obj["$date"].strip()
                    if iso_str.endswith("Z"):
                        iso_str = iso_str[:-1] + "+00:00"
                    try:
                        return datetime.fromisoformat(iso_str)
                    except ValueError as exc:
                        raise ValueError(t("mongodb_mcp.guard_invalid_date")) from exc
                if "$numberDecimal" in obj and isinstance(obj["$numberDecimal"], str):
                    dec_str = obj["$numberDecimal"].strip()
                    try:
                        bson_dec = importlib.import_module("bson.decimal128")
                        return bson_dec.Decimal128(dec_str)
                    except ImportError:
                        return dec_str
            return {k: self.convert_safe_extended_json(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.convert_safe_extended_json(item) for item in obj]
        return obj

    def _parse_sort_spec(self, sort_raw: str) -> list[tuple[str, int]] | None:
        text = (sort_raw or "").strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(t("mongodb_mcp.guard_invalid_json", field="sort", error=str(exc))) from exc

        pairs: list[tuple[str, int]] = []
        if isinstance(parsed, dict):
            items = list(parsed.items())
        elif isinstance(parsed, list):
            items = parsed
        else:
            raise ValueError(t("mongodb_mcp.guard_invalid_sort"))

        for entry in items:
            if not (isinstance(entry, (list, tuple)) and len(entry) == 2):
                raise ValueError(t("mongodb_mcp.guard_invalid_sort"))
            field, direction = entry[0], entry[1]
            if not isinstance(field, str) or not field.strip() or field.strip().startswith("$"):
                raise ValueError(t("mongodb_mcp.guard_invalid_sort"))
            if isinstance(direction, bool) or direction not in (1, -1):
                raise ValueError(t("mongodb_mcp.guard_invalid_sort"))
            pairs.append((field.strip(), int(direction)))
        return pairs or None

    def validate_find(
        self,
        filter_raw: str = "{}",
        projection_raw: str = "",
        sort_raw: str = "",
        limit: int = CONSTANTS.mongodb_find_default_limit,
        skip: int = 0,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, list[tuple[str, int]] | None, int, int]:
        """驗證 find 查詢參數（filter、projection、sort、limit、skip）並轉換安全 Extended JSON。"""
        valid_limit = validate_positive_int(limit, "limit", max_val=CONSTANTS.mongodb_find_max_limit)
        if isinstance(skip, bool) or not isinstance(skip, int) or skip < 0 or skip > CONSTANTS.mongodb_find_max_skip:
            raise ValueError(
                t("mongodb_mcp.guard_invalid_skip", value=repr(skip), max_val=CONSTANTS.mongodb_find_max_skip)
            )

        filter_obj = self.parse_json_object(filter_raw, "filter", allow_empty=True)
        self._walk_and_validate_expr(filter_obj)
        safe_filter = self.convert_safe_extended_json(filter_obj)

        safe_proj: dict[str, Any] | None = None
        if (projection_raw or "").strip():
            proj_obj = self.parse_json_object(projection_raw, "projection")
            self._walk_and_validate_expr(proj_obj)
            safe_proj = self.convert_safe_extended_json(proj_obj)

        sort_pairs = self._parse_sort_spec(sort_raw)
        return safe_filter, safe_proj, sort_pairs, valid_limit, skip

    def _validate_stage_list(self, stages: list[Any], *, depth: int) -> list[dict[str, Any]]:
        if depth > CONSTANTS.mongodb_max_query_depth:
            raise ValueError(t("mongodb_mcp.guard_depth_exceeded", max_depth=CONSTANTS.mongodb_max_query_depth))
        if not stages:
            raise ValueError(t("mongodb_mcp.guard_pipeline_empty"))
        if len(stages) > CONSTANTS.mongodb_max_pipeline_stages:
            raise ValueError(t("mongodb_mcp.guard_pipeline_too_long", max_stages=CONSTANTS.mongodb_max_pipeline_stages))

        validated: list[dict[str, Any]] = []
        for idx, stage in enumerate(stages):
            if not isinstance(stage, dict) or len(stage) != 1:
                raise ValueError(t("mongodb_mcp.guard_invalid_stage", index=idx))
            stage_name, stage_body = next(iter(stage.items()))
            if not isinstance(stage_name, str) or not stage_name.startswith("$"):
                raise ValueError(t("mongodb_mcp.guard_invalid_stage", index=idx))
            if stage_name in self.FORBIDDEN_STAGES:
                raise ValueError(t("mongodb_mcp.guard_forbidden_stage", stage=stage_name))
            if stage_name not in self.ALLOWED_AGGREGATE_STAGES:
                raise ValueError(t("mongodb_mcp.guard_unallowed_stage", stage=stage_name))

            self._walk_and_validate_expr(stage_body, depth=depth + 1)

            if stage_name in ("$lookup", "$unionWith", "$graphLookup"):
                if not isinstance(stage_body, dict):
                    raise ValueError(t("mongodb_mcp.guard_invalid_stage", index=idx))
                ref_coll = stage_body.get("from") or stage_body.get("coll")
                if isinstance(ref_coll, str) and ref_coll.strip():
                    self.validate_collection_name(ref_coll, f"{stage_name}.from")
                sub_pipe = stage_body.get("pipeline")
                if sub_pipe is not None:
                    if not isinstance(sub_pipe, list):
                        raise ValueError(t("mongodb_mcp.guard_invalid_stage", index=idx))
                    self._validate_stage_list(sub_pipe, depth=depth + 1)

            if stage_name == "$facet":
                if not isinstance(stage_body, dict) or not stage_body:
                    raise ValueError(t("mongodb_mcp.guard_invalid_stage", index=idx))
                for facet_pipe in stage_body.values():
                    if not isinstance(facet_pipe, list):
                        raise ValueError(t("mongodb_mcp.guard_invalid_stage", index=idx))
                    self._validate_stage_list(facet_pipe, depth=depth + 1)

            if stage_name == "$sample":
                if not isinstance(stage_body, dict):
                    raise ValueError(t("mongodb_mcp.guard_invalid_stage", index=idx))
                sample_size = stage_body.get("size")
                validate_positive_int(sample_size, "$sample.size", max_val=CONSTANTS.mongodb_find_max_limit)

            validated.append(self.convert_safe_extended_json(stage))
        return validated

    def validate_pipeline(self, pipeline_raw: str) -> list[dict[str, Any]]:
        """驗證聚合管線僅包含唯讀白名單階段（含遞迴子管線檢查）並轉換安全 Extended JSON。"""
        stages = self.parse_json_array(pipeline_raw, "pipeline")
        return self._validate_stage_list(stages, depth=0)

    @staticmethod
    def ensure_bounded_pipeline(stages: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
        """確保聚合管線尾端具備不超過 limit 的 $limit 邊界。"""
        if not stages:
            return [{"$limit": limit}]
        last = stages[-1]
        if "$limit" in last and isinstance(last["$limit"], int) and last["$limit"] <= limit:
            return stages
        return [*stages, {"$limit": limit}]


MONGO_QUERY_GUARD = MongoQueryGuard()
