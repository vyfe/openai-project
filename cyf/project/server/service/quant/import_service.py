from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import uuid
from datetime import datetime
from typing import Optional

from quant.db import quant_db
from quant.entities import QuantDailyBar, QuantImportBatch, QuantInstrument, QuantMinuteBar
from quant_client.constants import SUPPORTED_DATASET, SUPPORTED_DATASETS
from service.quant.common import infer_exchange, normalize_code, normalize_symbol, parse_trade_date, parse_trade_datetime, to_float
from service.quant.indicator_service import upsert_daily_indicators


def ensure_quant_runtime_dirs(bundle_dir: str):
    os.makedirs(bundle_dir, exist_ok=True)


def parse_bundle_bytes(file_bytes: bytes) -> dict:
    if file_bytes[:2] == b"\x1f\x8b":
        file_bytes = gzip.decompress(file_bytes)
    return json.loads(file_bytes.decode("utf-8"))


def _normalize_daily_records(records, source, source_run_id, data_source_version):
    normalized = []
    for item in records:
        code = normalize_code(item.get("code") or item.get("symbol"))
        exchange = str(item.get("exchange") or infer_exchange(code)).upper()
        normalized.append(
            {
                "symbol": normalize_symbol(item.get("symbol") or code),
                "code": code,
                "exchange": exchange,
                "trade_date": parse_trade_date(item.get("trade_date")),
                "adjust_flag": str(item.get("adjust_flag") or "qfq"),
                "open_price": to_float(item.get("open_price")),
                "high_price": to_float(item.get("high_price")),
                "low_price": to_float(item.get("low_price")),
                "close_price": to_float(item.get("close_price")),
                "preclose_price": to_float(item.get("preclose_price")),
                "volume": to_float(item.get("volume")),
                "amount": to_float(item.get("amount")),
                "turnover_rate": to_float(item.get("turnover_rate")),
                "pct_change": to_float(item.get("pct_change")),
                "change": to_float(item.get("change")),
                "amplitude_pct": to_float(item.get("amplitude_pct")),
                "source": source,
                "source_run_id": source_run_id,
                "data_source_version": data_source_version,
            }
        )
    return normalized


def _normalize_minute_records(records, source, source_run_id, data_source_version):
    normalized = []
    for item in records:
        code = normalize_code(item.get("code") or item.get("symbol"))
        exchange = str(item.get("exchange") or infer_exchange(code)).upper()
        trade_dt = parse_trade_datetime(item.get("trade_datetime"))
        trade_date = parse_trade_date(item.get("trade_date") or trade_dt.date())
        normalized.append(
            {
                "symbol": normalize_symbol(item.get("symbol") or code),
                "code": code,
                "exchange": exchange,
                "trade_datetime": trade_dt,
                "trade_date": trade_date,
                "interval": str(item.get("interval") or "5m"),
                "adjust_flag": str(item.get("adjust_flag") or "qfq"),
                "open_price": to_float(item.get("open_price")),
                "high_price": to_float(item.get("high_price")),
                "low_price": to_float(item.get("low_price")),
                "close_price": to_float(item.get("close_price")),
                "volume": to_float(item.get("volume")),
                "amount": to_float(item.get("amount")),
                "source": source,
                "source_run_id": source_run_id,
                "data_source_version": data_source_version,
            }
        )
    return normalized


def normalize_bundle(bundle: dict) -> dict:
    dataset = str(bundle.get("dataset") or "").strip()
    if dataset not in SUPPORTED_DATASETS:
        raise ValueError(f"不支持的数据集类型: {dataset}")

    records = bundle.get("records")
    if not isinstance(records, list) or not records:
        raise ValueError("records 不能为空")

    batch_id = str(bundle.get("batch_id") or uuid.uuid4().hex)
    source = str(bundle.get("source") or "").strip().lower()
    if not source:
        raise ValueError("source 不能为空")

    source_run_id = str(bundle.get("source_run_id") or batch_id)
    data_source_version = str(
        bundle.get("data_source_version") or ""
    )

    if dataset == SUPPORTED_DATASET:
        normalized_records = _normalize_daily_records(
            records, source, source_run_id, data_source_version
        )
    else:
        normalized_records = _normalize_minute_records(
            records, source, source_run_id, data_source_version
        )

    return {
        "dataset": dataset,
        "batch_id": batch_id,
        "source": source,
        "source_run_id": source_run_id,
        "records": normalized_records,
    }


def _chunked(items: list[dict], size: int = 500):
    for index in range(0, len(items), size):
        yield items[index:index + size]


def _persist_instruments(instrument_rows: dict, now: datetime) -> None:
    with quant_db.atomic():
        for chunk in _chunked(list(instrument_rows.values())):
            first = chunk[0]
            QuantInstrument.insert_many(chunk).on_conflict(
                conflict_target=[QuantInstrument.symbol],
                update={
                    QuantInstrument.code: first["code"],
                    QuantInstrument.exchange: first["exchange"],
                    QuantInstrument.market: "A_SHARE",
                    QuantInstrument.source: first["source"],
                    QuantInstrument.status: "active",
                    QuantInstrument.updated_at: now,
                    # 故意不写 name——大部分 provider（baostock/tencent/sina/akshare）
                    # 不返回 name 字段，bundle 里 name 为空；用 on_conflict_replace 会把
                    # 已有人工填写的中文名覆盖成空串。名称走专门的 refresh_names 流程回填。
                },
            ).execute()


def import_bundle(bundle: dict, file_name: str = "", payload_bytes: Optional[bytes] = None) -> dict:
    normalized = normalize_bundle(bundle)
    payload_sha256 = hashlib.sha256(payload_bytes or json.dumps(bundle, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    now = datetime.now()

    existing = QuantImportBatch.get_or_none(QuantImportBatch.batch_id == normalized["batch_id"])
    if existing:
        return existing.to_dict()

    batch = QuantImportBatch.create(
        batch_id=normalized["batch_id"],
        dataset=normalized["dataset"],
        source=normalized["source"],
        source_run_id=normalized["source_run_id"],
        file_name=file_name,
        payload_sha256=payload_sha256,
        status="running",
        records_total=len(normalized["records"]),
        created_at=now,
    )

    try:
        instrument_rows = {}
        bar_rows = []
        for item in normalized["records"]:
            name = str(item.get("name") or "").strip()
            instrument_rows[item["symbol"]] = {
                "symbol": item["symbol"],
                "code": item["code"],
                "exchange": item["exchange"],
                "market": "A_SHARE",
                "name": name,
                "source": item["source"],
                "status": "active",
                "created_at": now,
                "updated_at": now,
            }
            row = dict(item)
            row["created_at"] = now
            row["updated_at"] = now
            bar_rows.append(row)

        with quant_db.atomic():
            _persist_instruments(instrument_rows, now)
            if normalized["dataset"] == SUPPORTED_DATASET:
                for chunk in _chunked(bar_rows):
                    QuantDailyBar.insert_many(chunk).on_conflict_replace().execute()
            else:
                for chunk in _chunked(bar_rows):
                    QuantMinuteBar.insert_many(chunk).on_conflict_replace().execute()

        if normalized["dataset"] == SUPPORTED_DATASET and bar_rows:
            unique_symbols = list({row["symbol"] for row in bar_rows if row.get("symbol")})
            if unique_symbols:
                try:
                    adjust_flag = str(bar_rows[0].get("adjust_flag") or "qfq")
                    # 只重算本次导入覆盖到的日期区间的指标：指标均为因果，
                    # 更早日期的 bar 没变，其指标值也不会变（详见 indicator_service.upsert_daily_indicators）。
                    trade_dates = [row.get("trade_date") for row in bar_rows if row.get("trade_date")]
                    since_date = min(trade_dates) if trade_dates else None
                    upsert_daily_indicators(
                        symbols=unique_symbols,
                        adjust_flag=adjust_flag,
                        since_date=since_date,
                    )
                except Exception as exc:
                    logging.getLogger("quant").warning(
                        "指标写入失败（不影响导入结果）symbols=%s err=%s",
                        unique_symbols[:5],
                        exc,
                    )

        batch.status = "success"
        batch.records_imported = len(bar_rows)
        batch.finished_at = datetime.now()
        batch.message = "导入完成"
        batch.save()
        return batch.to_dict()
    except Exception as exc:
        batch.status = "failed"
        batch.finished_at = datetime.now()
        batch.message = str(exc)
        batch.save()
        raise


def fetch_import_batches(limit: int = 20):
    query = QuantImportBatch.select().order_by(QuantImportBatch.id.desc()).limit(limit)
    return [item.to_dict() for item in query.iterator()]
