"""Persist validated strategy DSL snapshots on a separate GitHub branch."""
import base64
import json
import math
import os
import re
from urllib.parse import quote

from aiohttp import ClientSession, ClientTimeout

API_ROOT = "https://api.github.com"
DEFAULT_REPOSITORY = "hoangthanh21022010-boop/api"
DEFAULT_BRANCH = "ai-strategy-state"
BASE_BRANCH = "main"
STRATEGY_PATH = "tai-xiu-ai-monitor/auto_strategies.json"
MAX_STRATEGIES = 40
MAX_FILE_BYTES = 256_000


class StrategySyncError(RuntimeError):
    pass


def is_enabled():
    return bool(os.environ.get("GH_STRATEGY_TOKEN"))


def build_snapshot(brain):
    strategies = []
    for row in brain.strategies(active_only=True)[:MAX_STRATEGIES]:
        try:
            spec = json.loads(row["code"])
        except (TypeError, ValueError):
            continue
        if not isinstance(spec, dict):
            continue
        strategies.append({
            "name": row["name"],
            "spec": spec,
            "wf_acc": float(row["wf_acc"] or 0),
            "weight": float(row["weight"] or 0),
            "generation": int(row["generation"] or 0),
            "parent": row["parent"],
        })
    return {"version": 1, "boards": {"mbs": strategies}}


def _validate_spec(spec, compiler, depth=0):
    if depth > 8 or not isinstance(spec, dict):
        raise StrategySyncError("invalid strategy DSL structure")
    kind = spec.get("kind")
    params = spec.get("params", {})
    if not isinstance(kind, str) or not isinstance(params, dict):
        raise StrategySyncError("invalid strategy kind or params")
    if kind == "vote":
        children = params.get("sub", [])
        if not isinstance(children, list) or len(children) > 8:
            raise StrategySyncError("invalid vote strategy")
        for child in children:
            _validate_spec(child, compiler, depth + 1)
    try:
        compiled = compiler(spec)
    except (TypeError, ValueError, OverflowError) as exc:
        raise StrategySyncError("strategy DSL is not supported") from exc
    if not callable(compiled):
        raise StrategySyncError("unsupported strategy kind")


def restore_snapshot(snapshot, brain, module):
    if not isinstance(snapshot, dict) or snapshot.get("version") != 1:
        raise StrategySyncError("unsupported strategy snapshot")
    boards = snapshot.get("boards")
    if not isinstance(boards, dict):
        raise StrategySyncError("strategy snapshot has no boards")

    entries = boards.get("mbs")
    if not isinstance(entries, list) or len(entries) > MAX_STRATEGIES:
        raise StrategySyncError("invalid mbs strategy list")

    pending = []
    names = set()
    for item in entries:
        if not isinstance(item, dict):
            raise StrategySyncError("invalid mbs strategy entry")
        spec = item.get("spec")
        _validate_spec(spec, module.compile_program)
        name_value = item.get("name")
        if not isinstance(name_value, str) or not name_value or len(name_value) > 110:
            raise StrategySyncError("invalid mbs strategy name")
        if name_value in names:
            raise StrategySyncError("duplicate mbs strategy name")
        names.add(name_value)
        wf_acc = float(item.get("wf_acc", 0))
        weight = float(item.get("weight", 0))
        generation = int(item.get("generation", 0))
        parent = item.get("parent")
        if (not math.isfinite(wf_acc) or not 0 <= wf_acc <= 1
                or not math.isfinite(weight) or not 0 <= weight <= 10
                or generation < 0
                or (parent is not None
                    and (not isinstance(parent, str) or len(parent) > 110))):
            raise StrategySyncError("invalid mbs strategy metadata")
        code = json.dumps(spec, ensure_ascii=False, separators=(",", ":"))
        params = spec.get("params", {})
        pending.append((
            name_value, spec["kind"], code, params, wf_acc,
            generation, parent, weight,
        ))

    for name, family, code, params, wf_acc, generation, parent, weight in pending:
        brain.upsert_strategy(
            name=name,
            family=family,
            code=code,
            params=params,
            wf_acc=wf_acc,
            generation=generation,
            parent=parent,
            weight=weight,
        )
    if names:
        placeholders = ",".join("?" for _ in names)
        brain.conn.execute(
            f"UPDATE strategies SET active=0 WHERE active=1"
            f" AND name NOT IN ({placeholders})",
            tuple(names),
        )
    else:
        brain.conn.execute("UPDATE strategies SET active=0 WHERE active=1")
    brain.conn.commit()
    return len(pending)


def _repository():
    repository = os.environ.get("GH_STRATEGY_REPO", DEFAULT_REPOSITORY)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise StrategySyncError("GH_STRATEGY_REPO must be owner/repository")
    return repository


def _validate_branch(branch):
    if not re.fullmatch(r"[A-Za-z0-9_.\-/]+", branch):
        raise StrategySyncError("invalid GitHub state branch")


def _configuration():
    branch = os.environ.get("GH_STRATEGY_BRANCH", DEFAULT_BRANCH)
    _validate_branch(branch)
    return _repository(), branch


async def _request(session, method, endpoint, payload=None):
    token = os.environ.get("GH_STRATEGY_TOKEN")
    url = f"{API_ROOT}/repos/{_repository()}/{endpoint}"
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    async with session.request(method, url, headers=headers, json=payload) as response:
        raw = await response.text()
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {"message": raw[:300]}
        return response.status, data


async def _branch_sha(session, branch):
    endpoint = f"branches/{quote(branch, safe='')}"
    status, data = await _request(session, "GET", endpoint)
    if status == 200:
        return data["commit"]["sha"]
    if status == 404:
        return None
    raise StrategySyncError(
        f"GitHub branch lookup failed ({status}): {data.get('message', 'unknown error')}")


async def _ensure_branch(session, branch):
    sha = await _branch_sha(session, branch)
    if sha:
        return
    base_sha = await _branch_sha(session, BASE_BRANCH)
    if not base_sha:
        raise StrategySyncError(f"base branch {BASE_BRANCH} was not found")
    status, data = await _request(session, "POST", "git/refs", {
        "ref": f"refs/heads/{branch}",
        "sha": base_sha,
    })
    if status in (201, 422) and await _branch_sha(session, branch):
        return
    raise StrategySyncError(
        f"GitHub branch creation failed ({status}): {data.get('message', 'unknown error')}")


async def _read_file(session, branch, path=STRATEGY_PATH,
                     max_bytes=MAX_FILE_BYTES):
    endpoint = f"contents/{quote(path, safe='/')}?ref={quote(branch, safe='')}"
    status, data = await _request(session, "GET", endpoint)
    if status == 404:
        return None, None
    if status != 200:
        raise StrategySyncError(
            f"GitHub strategy read failed ({status}): {data.get('message', 'unknown error')}")
    try:
        encoded = data["content"].encode("ascii")
        content = base64.b64decode(encoded).decode("utf-8")
    except (KeyError, UnicodeError, ValueError) as exc:
        raise StrategySyncError("GitHub strategy file is not valid base64 UTF-8") from exc
    if len(content.encode("utf-8")) > max_bytes:
        raise StrategySyncError("GitHub state file exceeds size limit")
    return content, data.get("sha")


def _validate_path(path):
    if (not isinstance(path, str) or not path or path.startswith("/")
            or any(part in {"", ".", ".."} for part in path.split("/"))):
        raise StrategySyncError("invalid GitHub state file path")


async def read_text_from_github(path, branch, max_bytes=MAX_FILE_BYTES):
    if not os.environ.get("GH_STRATEGY_TOKEN"):
        return None
    _validate_path(path)
    _validate_branch(branch)
    timeout = ClientTimeout(total=20)
    async with ClientSession(timeout=timeout) as session:
        if not await _branch_sha(session, branch):
            return None
        content, _ = await _read_file(session, branch, path, max_bytes)
    return content


async def publish_text_to_github(path, content, branch, message,
                                 max_bytes=MAX_FILE_BYTES):
    if not os.environ.get("GH_STRATEGY_TOKEN"):
        return False
    _validate_path(path)
    _validate_branch(branch)
    if len(content.encode("utf-8")) > max_bytes:
        raise StrategySyncError("GitHub state file exceeds size limit")

    timeout = ClientTimeout(total=20)
    async with ClientSession(timeout=timeout) as session:
        await _ensure_branch(session, branch)
        current, sha = await _read_file(session, branch, path, max_bytes)
        if current == content:
            return False
        payload = {
            "message": message,
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "branch": branch,
        }
        if sha:
            payload["sha"] = sha
        endpoint = f"contents/{quote(path, safe='/')}"
        status, data = await _request(session, "PUT", endpoint, payload)
        if status not in (200, 201):
            raise StrategySyncError(
                f"GitHub state update failed ({status}): "
                f"{data.get('message', 'unknown error')}")
    return True


async def restore_from_github(brain, module):
    token = os.environ.get("GH_STRATEGY_TOKEN")
    if not token:
        return 0
    _, branch = _configuration()
    timeout = ClientTimeout(total=20)
    async with ClientSession(timeout=timeout) as session:
        if not await _branch_sha(session, branch):
            return 0
        content, _ = await _read_file(session, branch)
    if content is None:
        return 0
    try:
        snapshot = json.loads(content)
    except ValueError as exc:
        raise StrategySyncError("GitHub strategy file contains invalid JSON") from exc
    return restore_snapshot(snapshot, brain, module)


async def publish_to_github(brain):
    token = os.environ.get("GH_STRATEGY_TOKEN")
    if not token:
        return False
    _, branch = _configuration()
    snapshot = build_snapshot(brain)
    content = json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    return await publish_text_to_github(
        STRATEGY_PATH, content, branch, "Update evolved Tài Xỉu strategies")
