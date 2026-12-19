"""Persist Mini dice results as daily JSON files on a separate GitHub branch."""
import json
import os
from datetime import date, datetime, timedelta, timezone

import strategy_git_sync

HISTORY_BRANCH = "ai-history-state"
HISTORY_ROOT = "tai-xiu-ai-monitor/history/mbs"
MANIFEST_PATH = f"{HISTORY_ROOT}/manifest.json"
MAX_HISTORY_FILE_BYTES = 900_000


class HistorySyncError(RuntimeError):
    pass


def is_enabled():
    return strategy_git_sync.is_enabled()


def _branch():
    return os.environ.get("GH_HISTORY_BRANCH", HISTORY_BRANCH)


def _validate_day(day):
    try:
        parsed = date.fromisoformat(day)
    except (TypeError, ValueError) as exc:
        raise HistorySyncError("invalid history date") from exc
    if parsed.isoformat() != day:
        raise HistorySyncError("invalid history date")
    return parsed


def _day_path(day):
    parsed = _validate_day(day)
    return f"{HISTORY_ROOT}/{parsed.year:04d}/{parsed.month:02d}/{parsed.day:02d}.json"


def _record_from_row(row):
    updated_at = datetime.fromtimestamp(float(row["seen_at"]), timezone.utc)
    dice = row["dice"] or ""
    return {
        "round_no": int(row["round_no"]),
        "ket_qua": "TAI" if int(row["tai"]) else "XIU",
        "tong": int(row["total"]) if row["total"] is not None else None,
        "dice": [int(face) for face in dice]
        if len(dice) == 3 and all(face in "123456" for face in dice)
        else None,
        "update_at": updated_at.strftime("%H:%M:%S"),
    }


def build_day_snapshot(brain, day):
    _validate_day(day)
    rows = brain.conn.execute(
        "SELECT round_no, session, tai, dice, total, seen_at"
        " FROM history.rounds WHERE date(seen_at, 'unixepoch')=?"
        " ORDER BY round_no",
        (day,),
    ).fetchall()
    return [_record_from_row(row) for row in rows]


def _validated_record(record, day):
    if not isinstance(record, dict):
        raise HistorySyncError("invalid history record")
    round_no = record.get("round_no")
    dice = record.get("dice")
    total = record.get("tong")
    outcome = record.get("ket_qua")
    update_at = record.get("update_at")
    if (type(round_no) is not int or round_no <= 0
            or (dice is not None and (
                not isinstance(dice, list) or len(dice) != 3
                or any(type(face) is not int or not 1 <= face <= 6
                       for face in dice)))
            or (total is not None and (
                type(total) is not int or not 3 <= total <= 18))
            or outcome not in ("TAI", "XIU")
            or not isinstance(update_at, str)):
        raise HistorySyncError("invalid history record fields")
    try:
        parsed_time = datetime.strptime(update_at, "%H:%M:%S").time()
    except ValueError as exc:
        raise HistorySyncError("invalid history update time") from exc
    if (total is not None
            and outcome != ("TAI" if total > 10 else "XIU")):
        raise HistorySyncError("history result does not match its total")
    if dice and total is not None and sum(dice) != total:
        raise HistorySyncError("history total does not match its dice")
    return {
        "round_no": round_no,
        "ket_qua": outcome,
        "tong": total,
        "dice": dice,
        "update_at": parsed_time.strftime("%H:%M:%S"),
    }


def _parse_day_snapshot(content, day):
    try:
        snapshot = json.loads(content)
    except ValueError as exc:
        raise HistorySyncError("GitHub history file contains invalid JSON") from exc
    if isinstance(snapshot, dict):
        if (snapshot.get("version") != 1 or snapshot.get("board") != "mbs"
                or snapshot.get("date") != day
                or not isinstance(snapshot.get("rounds"), list)):
            raise HistorySyncError("unsupported GitHub history snapshot")
        # Convert files written by the previous snapshot envelope to the
        # compact result-array format on the next sync.
        legacy = []
        for item in snapshot["rounds"]:
            if not isinstance(item, dict):
                raise HistorySyncError("invalid legacy history record")
            try:
                observed_at = datetime.fromisoformat(
                    item["observed_at"].replace("Z", "+00:00"))
                if observed_at.astimezone(timezone.utc).date().isoformat() != day:
                    raise HistorySyncError(
                        "history record date does not match its file")
                dice_string = item.get("dice")
                legacy.append({
                    "round_no": item["round_no"],
                    "ket_qua": item["outcome"],
                    "tong": item.get("total"),
                    "dice": ([int(face) for face in dice_string]
                             if isinstance(dice_string, str) and len(dice_string) == 3
                             else None),
                    "update_at": observed_at.astimezone(timezone.utc).strftime(
                        "%H:%M:%S"),
                })
            except (KeyError, TypeError, ValueError) as exc:
                raise HistorySyncError("invalid legacy history record") from exc
        snapshot = legacy
    if not isinstance(snapshot, list):
        raise HistorySyncError("unsupported GitHub history snapshot")
    records = {}
    for item in snapshot:
        record = _validated_record(item, day)
        if record["round_no"] in records:
            raise HistorySyncError("duplicate round in GitHub history file")
        records[record["round_no"]] = record
    return records


def _merge_records(remote, local):
    merged = dict(remote)
    for round_no, record in local.items():
        old = merged.get(round_no, {})
        current = dict(old)
        for key, value in record.items():
            if key == "dice" and value is None and old.get("dice"):
                continue
            if key == "total" and value is None and old.get("total") is not None:
                continue
            current[key] = value
        merged[round_no] = current
    return merged


def _parse_manifest(content):
    try:
        manifest = json.loads(content)
    except ValueError as exc:
        raise HistorySyncError("GitHub history manifest contains invalid JSON") from exc
    if (not isinstance(manifest, dict) or manifest.get("version") != 1
            or manifest.get("board") != "mbs"
            or not isinstance(manifest.get("days"), list)):
        raise HistorySyncError("unsupported GitHub history manifest")
    days = set()
    for day in manifest["days"]:
        _validate_day(day)
        days.add(day)
    return days


async def _read_manifest():
    content = await strategy_git_sync.read_text_from_github(
        MANIFEST_PATH, _branch())
    return set() if content is None else _parse_manifest(content)


async def restore_history_from_github(brain):
    if not strategy_git_sync.is_enabled():
        return 0
    days = await _read_manifest()
    restored = 0
    try:
        for day in sorted(days):
            content = await strategy_git_sync.read_text_from_github(
                _day_path(day), _branch(), MAX_HISTORY_FILE_BYTES)
            if content is None:
                raise HistorySyncError(f"GitHub history file is missing for {day}")
            records = _parse_day_snapshot(content, day)
            for record in records.values():
                observed_at = datetime.strptime(
                    f"{day}T{record['update_at']}",
                    "%Y-%m-%dT%H:%M:%S",
                ).replace(tzinfo=timezone.utc).timestamp()
                tai = int(record["ket_qua"] == "TAI")
                dice = "".join(str(face) for face in record["dice"] or [])
                cursor = brain.conn.execute(
                    "INSERT OR IGNORE INTO history.rounds"
                    " (round_no, session, tai, dice, total, seen_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (record["round_no"], record["round_no"], tai,
                     dice, record["tong"], observed_at),
                )
                restored += cursor.rowcount
                if dice:
                    brain.conn.execute(
                        "UPDATE history.rounds SET dice=?, total=?, tai=?,"
                        " session=COALESCE(session, ?)"
                        " WHERE round_no=? AND (dice IS NULL OR dice='')",
                        (dice, record["tong"], tai,
                         record["round_no"], record["round_no"]),
                    )
        brain.conn.commit()
    except Exception:
        brain.conn.rollback()
        raise
    return restored


async def sync_history_to_github(brain, days=None):
    if not strategy_git_sync.is_enabled():
        return 0
    if days is None:
        rows = brain.conn.execute(
            "SELECT DISTINCT date(seen_at, 'unixepoch') AS day"
            " FROM history.rounds ORDER BY day"
        ).fetchall()
        days = {row["day"] for row in rows}
    else:
        days = {_validate_day(day).isoformat() for day in days}

    manifest_days = await _read_manifest()
    updated = 0
    for day in sorted(days):
        snapshot = build_day_snapshot(brain, day)
        local = {
            record["round_no"]: _validated_record(record, day)
            for record in snapshot
        }
        if not local:
            continue
        path = _day_path(day)
        remote_content = await strategy_git_sync.read_text_from_github(
            path, _branch(), MAX_HISTORY_FILE_BYTES)
        remote = (
            {} if remote_content is None
            else _parse_day_snapshot(remote_content, day)
        )
        records = _merge_records(remote, local)
        snapshot = [
            records[key] for key in sorted(records)
        ]
        content = json.dumps(
            snapshot, ensure_ascii=False, indent=2) + "\n"
        if len(content.encode("utf-8")) > MAX_HISTORY_FILE_BYTES:
            raise HistorySyncError(f"history file for {day} exceeds size limit")
        changed = await strategy_git_sync.publish_text_to_github(
            path, content, _branch(),
            f"Update Mini history for {day}", MAX_HISTORY_FILE_BYTES)
        updated += int(changed)
        manifest_days.add(day)

    if manifest_days:
        manifest = {
            "version": 1,
            "board": "mbs",
            "days": sorted(manifest_days),
        }
        content = json.dumps(
            manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        changed = await strategy_git_sync.publish_text_to_github(
            MANIFEST_PATH, content, _branch(),
            "Update Mini history index")
        updated += int(changed)
    return updated


def recent_history_days():
    today = datetime.now(timezone.utc).date()
    return {today.isoformat(), (today - timedelta(days=1)).isoformat()}
