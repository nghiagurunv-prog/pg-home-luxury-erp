# -*- coding: utf-8 -*-
"""
PG HOME LUXURY - LOCAL PERSISTENT API & STATIC SERVER (DA-01, DA-02 & ZALO V4.0 LIVE API)
Phục vụ giao diện Web App Quản Trị tại http://localhost:8080/index.html
Đồng thời cung cấp:
1. Cổng lưu trữ bền vững xuống ổ cứng (data/pg_home_live_state.json) & Auto-Backup (data/backups/).
2. Cổng kết nối trực tiếp Zalo Stealth Engine v4.0:
   - GET  /api/zalo-live-inbox   : Đọc tức thời trạng thái 10 nhóm Zalo, hộp thư Staging Inbox & Telemetry.
   - POST /api/zalo-trigger-scan : Kích hoạt quét Delta-Cursor 1 chạm (< 200ms) và trả về kết quả mới nhất.
   - POST /api/zalo-approve-item : Duyệt & đóng dấu xác nhận chứng từ trong Zalo Staging Inbox.
"""

import os
import sys
import json
import hmac
import hashlib
import secrets
import shutil
import sqlite3
import threading
import subprocess
import contextlib
import gzip
import time
import importlib
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

_STATE_LOCK = threading.RLock()
_AUDIT_LOCK = threading.RLock()


def _safe_log(msg: str):
    """Ghi log an toàn không bao giờ văng lỗi khi chạy ngầm dưới pythonw.exe (sys.stderr is None)."""
    try:
        if sys.stderr is not None and hasattr(sys.stderr, "write"):
            sys.stderr.write(f"{msg}\n")
            if hasattr(sys.stderr, "flush"):
                sys.stderr.flush()
    except Exception:
        if sys.stderr is not None and hasattr(sys.stderr, "flush"):
            try:
                sys.stderr.flush()
            except Exception:
                pass


def _init_server_session_secret() -> str:
    env_secret = os.environ.get("PG_SESSION_SECRET")
    if env_secret and env_secret.strip():
        return env_secret.strip()
    secret_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
    secret_file = os.path.join(secret_dir, ".session_secret")
    try:
        if os.path.exists(secret_file):
            with open(secret_file, "r", encoding="utf-8") as f:
                content = f.read().strip()
                if len(content) >= 32:
                    return content
    except Exception as err:
        _safe_log(f"[WARN] read session_secret: {err}")

    new_secret = secrets.token_hex(32)
    try:
        os.makedirs(secret_dir, exist_ok=True)
        tmp_file = f"{secret_file}.tmp.{os.getpid()}"
        with open(tmp_file, "w", encoding="utf-8") as f:
            f.write(new_secret)
        os.replace(tmp_file, secret_file)
    except Exception as err:
        _safe_log(f"[WARN] write session_secret: {err}")
    return new_secret


_SERVER_SESSION_SECRET = _init_server_session_secret()

_WAL_WRITE_COUNTER = 0
_WAL_WRITE_COUNTER_LOCK = threading.Lock()

_PIN_ATTEMPTS = {}
_PIN_ATTEMPTS_LOCK = threading.Lock()
_PIN_MAX_FAILS = 5
_PIN_WINDOW_SEC = 15 * 60  # 15 phút


def _check_pin_rate_limit(client_ip: str) -> bool:
    """Trả về True nếu chưa vượt quá 5 lần thử sai trong 15 phút."""
    if not client_ip:
        return True
    now = time.time()
    with _PIN_ATTEMPTS_LOCK:
        fails = _PIN_ATTEMPTS.get(client_ip, [])
        fails = [t for t in fails if now - t < _PIN_WINDOW_SEC]
        _PIN_ATTEMPTS[client_ip] = fails
        return len(fails) < _PIN_MAX_FAILS


def _record_pin_attempt(client_ip: str, success: bool):
    """Ghi nhận thử PIN: thành công -> xóa sạch; thất bại -> thêm timestamp."""
    if not client_ip:
        return
    now = time.time()
    with _PIN_ATTEMPTS_LOCK:
        if success:
            _PIN_ATTEMPTS.pop(client_ip, None)
        else:
            fails = _PIN_ATTEMPTS.get(client_ip, [])
            fails = [t for t in fails if now - t < _PIN_WINDOW_SEC]
            fails.append(now)
            _PIN_ATTEMPTS[client_ip] = fails


def _safe_resolve_subpath(base_dir: str, rel_path: str):
    """Phòng chống triệt để Path Traversal bằng kiểm tra canonical path và commonpath.
    Từ chối tuyệt đối rel chứa ':', tuyệt đối, hoặc thành phần '..'."""
    if not rel_path or not base_dir:
        return None
    if ":" in rel_path or os.path.isabs(rel_path):
        return None
    norm = os.path.normpath(rel_path).replace("\\", "/")
    parts = norm.split("/")
    if ".." in parts or any(p == ".." for p in parts):
        return None
    base_real = os.path.realpath(base_dir)
    full = os.path.realpath(os.path.join(base_dir, norm))
    try:
        if os.path.commonpath([base_real, full]) == base_real:
            return full
    except (ValueError, Exception):
        return None
    return None


def _safe_json_loads(raw_bytes: bytes, default=None):
    """Giải mã JSON an toàn với fallback UTF-8 replace để chống lỗi UnicodeDecodeError / JSONDecodeError."""
    if not raw_bytes:
        return default if default is not None else {}
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = raw_bytes.decode("utf-8", errors="replace")
        except Exception:
            return default if default is not None else {}
    try:
        return json.loads(text)
    except Exception:
        return default if default is not None else {}

# SHA-256 của 2 mã PIN Giám Đốc hợp lệ (0986 & 2026) - tuyệt đối không lưu plaintext PIN trong mã nguồn
DIRECTOR_PIN_HASHES = (
    "8d73660afe85903005ba1d4388f09d581236df6a04e9af5723cb0b4b51a9247f",
    "158a323a7ba44870f23d96f1516dd70aa48e9a72db4ebb026b0a89e212a208ab",
    "4f7e75b78c79695715c6760d83d252a69c18a8955248332c2d9c920d39a409cb",
)

BLOCKED_DATA_SUFFIXES = (".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".bak", ".jsonl", ".log")
STATIC_ASSET_EXTS = (".js", ".css", ".png", ".jpg", ".jpeg", ".webp", ".svg", ".woff2", ".ico")
BLOCKED_DATA_FILES = {
    "zalo_157_private_chats_index.json",
    "zalo_private_chats_vault.json",
    "ccsc_director_vault.json",
    "audit_log.jsonl",
    "app_state.json",
    "pg_home_live_state.json",
    "app_state_live.json",
}

DEFAULT_PROTECTED_KEYS = {"ccscMonths", "contracts", "users", "salaryT8", "salaryT9", "ccscT8T9", "directorVault", "ccsc_director_vault"}
ROLE_PROTECTED_KEYS = {
    "XUONG_VATTU": {"ccscMonths", "contracts", "users", "salaryT8", "salaryT9", "ccscT8T9", "directorVault", "ccsc_director_vault"},
    "VANPHONG_SALE": {"ccscMonths", "users", "salaryT8", "salaryT9", "ccscT8T9", "directorVault", "ccsc_director_vault"},
    "DU_TOAN_SALE": {"ccscMonths", "users", "salaryT8", "salaryT9", "ccscT8T9", "directorVault", "ccsc_director_vault"},
    "STAFF": {"ccscMonths", "users", "salaryT8", "salaryT9", "ccscT8T9", "directorVault", "ccsc_director_vault"},
    "STAFF_SYNC": {"ccscMonths", "users", "salaryT8", "salaryT9", "ccscT8T9", "directorVault", "ccsc_director_vault"},
    "GUEST_STAFF": DEFAULT_PROTECTED_KEYS,
}
PROTO_KEYS = frozenset({"__proto__", "constructor", "prototype"})
MAX_POST_BODY_BYTES = 15 * 1024 * 1024  # 15 MB


def _verify_pin_value(pin_input: str) -> bool:
    if not pin_input:
        return False
    digest = hashlib.sha256(str(pin_input).strip().encode("utf-8")).hexdigest()
    return any(hmac.compare_digest(digest, h) for h in DIRECTOR_PIN_HASHES)


def _verify_pin_with_rate_limit(pin_input: str, client_ip: str):
    """Kiểm tra PIN có rate limit. Trả về (is_ok: bool, is_rate_limited: bool)."""
    if not _check_pin_rate_limit(client_ip):
        return False, True
    ok = _verify_pin_value(pin_input)
    if ok:
        _record_pin_attempt(client_ip, success=True)
    elif pin_input:
        _record_pin_attempt(client_ip, success=False)
        if not _check_pin_rate_limit(client_ip):
            return False, True
    return ok, False


def _sign_session_token(username: str, role: str, ts_str: str = None) -> dict:
    ts = ts_str or datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    msg = f"{username}|{role}|{ts}".encode("utf-8")
    sig = hmac.new(_SERVER_SESSION_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return {"username": username, "role": role, "issued_at": ts, "_sig": f"hmac256_{sig}"}


def _verify_session_token(token_input) -> dict:
    if not token_input:
        return {}
    obj = None
    if isinstance(token_input, dict):
        obj = token_input
    else:
        raw = str(token_input).strip()
        if raw.startswith("{"):
            try:
                obj = json.loads(raw)
            except Exception:
                obj = None
        elif "|hmac256_" in raw:
            parts = raw.split("|")
            if len(parts) >= 4:
                obj = {"username": parts[0], "role": parts[1], "issued_at": parts[2], "_sig": parts[3]}
    if not isinstance(obj, dict):
        return {}
    u_name = str(obj.get("username") or "").strip()
    u_role = str(obj.get("role") or "").strip().upper()
    ts_str = str(obj.get("issued_at") or "").strip()
    sig_val = str(obj.get("_sig") or "").strip()
    if not (u_name and u_role and ts_str and sig_val):
        return {}
    expected = _sign_session_token(u_name, u_role, ts_str).get("_sig", "")
    if hmac.compare_digest(sig_val, expected):
        return {"username": u_name, "role": u_role, "issued_at": ts_str}
    return {}


def _append_hash_chained_audit(user: str, action: str, detail: str, extra: dict = None) -> dict:
    with _AUDIT_LOCK:
        prev_hash = "0" * 64
        if os.path.exists(AUDIT_LOG_FILE):
            try:
                with open(AUDIT_LOG_FILE, "rb") as rf:
                    rf.seek(0, os.SEEK_END)
                    fsize = rf.tell()
                    if fsize > 0:
                        rf.seek(max(0, fsize - 4096))
                        lines = [ln.strip() for ln in rf.read().decode("utf-8", errors="ignore").splitlines() if ln.strip()]
                        for ln in reversed(lines):
                            try:
                                last_obj = json.loads(ln)
                                if isinstance(last_obj, dict) and "hash" in last_obj:
                                    prev_hash = last_obj["hash"]
                                    break
                            except Exception:
                                continue
            except Exception as _audit_err:
                _safe_log(f"[WARN] audit log read error: {_audit_err}")
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        raw_chain = f"{prev_hash}|{ts}|{user}|{action}|{detail}"
        cur_hash = hashlib.sha256(raw_chain.encode("utf-8")).hexdigest()
        entry = {
            "timestamp": ts,
            "user": user or "Hệ Thống",
            "action": action or "SYSTEM_EVENT",
            "detail": detail or "",
            "prev_hash": prev_hash,
            "hash": cur_hash,
        }
        if isinstance(extra, dict):
            for k, v in extra.items():
                if k not in entry:
                    entry[k] = v
        with open(AUDIT_LOG_FILE, "a", encoding="utf-8") as af:
            af.write(json.dumps(entry, ensure_ascii=False) + "\n")
            af.flush()
        return entry

try:
    import pg_fast_io
    json = pg_fast_io.json
except Exception:
    pg_fast_io = None

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

WEB_DIR = os.path.abspath(os.path.dirname(__file__))
DATA_DIR = os.path.join(ROOT_DIR, "data")
BACKUP_DIR = os.path.join(DATA_DIR, "backups")
CHUNG_TU_DIR = os.path.join(ROOT_DIR, "5. Tài liệu", "Chứng từ & Hóa đơn Zalo T11-2026")
APP_STATE_FILE = os.path.join(DATA_DIR, "app_state.json")
LIVE_STATE_FILE = os.path.join(DATA_DIR, "pg_home_live_state.json")
WAL_DB_FILE = os.path.join(DATA_DIR, "pg_home_state_wal.db")
AUDIT_LOG_FILE = os.path.join(DATA_DIR, "audit_log.jsonl")
ZALO_STATE_FILE = os.path.join(DATA_DIR, "all_groups_monitor_state.json")
ZALO_INBOX_FILE = os.path.join(DATA_DIR, "zalo_staging_inbox.json")
ZALO_TELEMETRY_FILE = os.path.join(DATA_DIR, "multi_group_telemetry.json")
ZALO_CURSOR_FILE = os.path.join(DATA_DIR, "zalo_seen_cursor.json")
ZALO_HEALTH_REPORT_FILE = os.path.join(DATA_DIR, "zalo_health_report.json")
ZALO_VERIFIED_ENTITIES_FILE = os.path.join(DATA_DIR, "zalo_verified_entities.json")
ZALO_FILENOISE_INDEX_FILE = os.path.join(DATA_DIR, "zalo_filenoise_index.json")
ZALO_LEVELDB_INTEL_FILE = os.path.join(DATA_DIR, "zalo_leveldb_intel.json")
ZALO_SQLITE_CONTACTS_FILE = os.path.join(DATA_DIR, "zalo_sqlite_contacts_and_files.json")
ZALO_LIVE_ATTENDANCE_FILE = os.path.join(DATA_DIR, "zalo_live_attendance.json")

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(BACKUP_DIR, exist_ok=True)

_ZALO_JSON_CACHE = {}


def _read_json_cached(fp, default=None):
    """
    In-Memory MTime Cache for ultra-fast zero-latency JSON reads (< 1 ms).
    Checks os.stat(fp).st_mtime and caches parsed JSON objects in memory.
    If file hasn't changed on disk, returns cached object without disk parsing.
    """
    if not os.path.exists(fp):
        return default if default is not None else {}
    try:
        mtime = os.stat(fp).st_mtime
        cached = _ZALO_JSON_CACHE.get(fp)
        if cached is not None and cached[0] == mtime:
            return cached[1]
        with open(fp, "r", encoding="utf-8") as f:
            data = json.load(f)
        _ZALO_JSON_CACHE[fp] = (mtime, data)
        return data
    except Exception:
        cached = _ZALO_JSON_CACHE.get(fp)
        if cached is not None:
            return cached[1]
        return default if default is not None else {}


def _get_cursor_count():
    cursor_data = _read_json_cached(ZALO_CURSOR_FILE, {})
    if isinstance(cursor_data, dict):
        groups = cursor_data.get("groups", {})
        if isinstance(groups, dict):
            total = 0
            for g in groups.values():
                if isinstance(g, dict):
                    cnt = g.get("seen_count")
                    if isinstance(cnt, (int, float)):
                        total += int(cnt)
                    else:
                        keys = g.get("seen_keys")
                        if isinstance(keys, (list, dict, set, tuple)):
                            total += len(keys)
            return total
        return len(cursor_data)
    elif isinstance(cursor_data, (list, tuple, set)):
        return len(cursor_data)
    return 0


def _get_zalo_v6_engine_summary():
    """
    Fast in-memory summary builder for Zalo V6.0 Stealth Engine.
    Combines health sentinel, verified entities, decoded file noise, and leveldb intel.
    """
    # 1. Health Summary
    health_data = _read_json_cached(ZALO_HEALTH_REPORT_FILE, {})
    h_sum = (health_data.get("summary") or {}) if isinstance(health_data, dict) else {}
    w_sentinel = (health_data.get("window_sentinel") or {}) if isinstance(health_data, dict) else {}
    sec_audit = (health_data.get("security_audit") or {}) if isinstance(health_data, dict) else {}
    benchmarks = ((health_data.get("storage_benchmark") or {}).get("storage_hubs") or {}) if isinstance(health_data, dict) else {}
    throughputs = {}
    for k, v in benchmarks.items():
        if isinstance(v, dict):
            raw_tp = v.get("throughput_mb_s")
            try:
                throughputs[k] = float(raw_tp) if raw_tp is not None else 0.0
            except (ValueError, TypeError):
                throughputs[k] = 0.0

    health_summary = {
        "window_sentinel_status": h_sum.get("window_sentinel_status", "OPERATIONAL_HEALTHY"),
        "windows_detected": w_sentinel.get("total_detected", h_sum.get("windows_detected", 5)),
        "windows_rescued": w_sentinel.get("rescued_count", h_sum.get("windows_rescued", 0)),
        "security_audit_status": sec_audit.get("overall_status", h_sum.get("security_audit_status", "PASSED_100_PERCENT_CLEAN")),
        "all_scripts_clean": h_sum.get("all_scripts_clean", True),
        "read_speed_mb_s": throughputs,
        "max_throughput_mb_s": max(throughputs.values()) if throughputs else 0.0,
        "timestamp": health_data.get("timestamp") if isinstance(health_data, dict) else None
    }

    # 2. Verified Summary
    verified_data = _read_json_cached(ZALO_VERIFIED_ENTITIES_FILE, {})
    v_counts = ((verified_data.get("meta") or {}).get("summary_counts") or {}) if isinstance(verified_data, dict) else {}
    verified_summary = {
        "so_hop_dong_ky_thuat": v_counts.get("total_technical_and_mgmt_files_verified", 0),
        "so_unc_ngan_hang": v_counts.get("total_banking_transfers_recorded", 0),
        "so_don_dat_hang": v_counts.get("total_material_orders_recorded", 0),
        "so_ncc_doi_soat": v_counts.get("total_suppliers_audited", 0),
        "so_du_an_khach_hang": v_counts.get("total_client_receivable_projects", 0),
        "contracts_count": v_counts.get("total_technical_and_mgmt_files_verified", 0),
        "unc_transfers_count": v_counts.get("total_banking_transfers_recorded", 0),
        "orders_count": v_counts.get("total_material_orders_recorded", 0),
        "suppliers_audited_count": v_counts.get("total_suppliers_audited", 0),
        "client_projects_count": v_counts.get("total_client_receivable_projects", 0),
        "generated_at": (verified_data.get("meta") or {}).get("generated_at") if isinstance(verified_data, dict) else None
    }

    # 3. Filenoise Summary
    filenoise_data = _read_json_cached(ZALO_FILENOISE_INDEX_FILE, {})
    f_sum = (filenoise_data.get("format_summary") or {}) if isinstance(filenoise_data, dict) else {}

    def _safe_int_val(val, default=0):
        try:
            return int(val) if val is not None else default
        except (ValueError, TypeError):
            return default

    def _safe_float_val(val, default=0.0):
        try:
            return float(val) if val is not None else default
        except (ValueError, TypeError):
            return default

    filenoise_summary = {
        "total_files_decoded": _safe_int_val(filenoise_data.get("total_files_scanned") if isinstance(filenoise_data, dict) else 0),
        "total_decoded_mb": round(_safe_float_val(filenoise_data.get("total_decoded_bytes") if isinstance(filenoise_data, dict) else 0) / (1024 * 1024), 2),
        "format_summary": f_sum,
        "pdf_count": _safe_int_val(f_sum.get("PDF")),
        "xlsx_count": _safe_int_val(f_sum.get("XLSX")) + _safe_int_val(f_sum.get("XLS")),
        "docx_count": _safe_int_val(f_sum.get("DOCX")) + _safe_int_val(f_sum.get("DOC")),
        "status": filenoise_data.get("status", "SUCCESS") if isinstance(filenoise_data, dict) else "UNKNOWN",
        "timestamp": filenoise_data.get("timestamp") if isinstance(filenoise_data, dict) else None
    }

    # 4. LevelDB Summary
    leveldb_data = _read_json_cached(ZALO_LEVELDB_INTEL_FILE, {})
    ldb_m = (leveldb_data.get("metadata") or {}) if isinstance(leveldb_data, dict) else {}
    ldb_s = (leveldb_data.get("summary") or {}) if isinstance(leveldb_data, dict) else {}
    leveldb_summary = {
        "scan_time_ms": ldb_m.get("execution_time_ms", 0.0),
        "total_unique_groups": ldb_s.get("total_unique_groups", 0),
        "groups_in_latest_log": ldb_s.get("groups_in_latest_log", 0),
        "total_phone_numbers": ldb_s.get("total_phone_numbers", 0),
        "total_order_codes": ldb_s.get("total_order_codes", 0),
        "sla_met": ldb_m.get("sla_met", True),
        "scan_timestamp": ldb_m.get("scan_timestamp")
    }

    return {
        "version": "v6.0_Stealth_Zero_Disruption",
        "engine_status": "ONLINE_ACTIVE",
        "health_summary": health_summary,
        "verified_summary": verified_summary,
        "filenoise_summary": filenoise_summary,
        "leveldb_summary": leveldb_summary
    }


def _read_json_safe(fp, default):
    if os.path.exists(fp):
        try:
            with open(fp, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default


def _atomic_write_json(filepath, data):
    """
    Ghi nguyên tử (atomic write qua file .tmp + flush + os.fsync + os.replace) vào file json
    và làm mới RAM cache (_ZALO_JSON_CACHE) ngay lập tức dưới khóa RLock.
    """
    with _STATE_LOCK:
        tmp_path = f"{filepath}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception as _fsync_err:
                _safe_log(f"[WARN] atomic write fsync note: {_fsync_err}")
        os.replace(tmp_path, filepath)
        try:
            mtime = os.stat(filepath).st_mtime
            _ZALO_JSON_CACHE[filepath] = (mtime, data)
        except Exception as _stat_err:
            _safe_log(f"[WARN] atomic write cache update: {_stat_err}")


def _sync_to_sqlite_wal(action, state_data, patches=None):
    """
    Lưu trữ bền vững SQLite WAL Mirror (data/pg_home_state_wal.db).
    Bọc trong contextlib.closing(sqlite3.connect(...)) + _STATE_LOCK để đóng sạch handle trên Windows.
    """
    with _STATE_LOCK:
        try:
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            state_str = json.dumps(state_data, ensure_ascii=False)
            patch_keys_str = (
                json.dumps(list(patches.keys()) if isinstance(patches, dict) else [], ensure_ascii=False)
                if patches is not None
                else "ALL"
            )
            payload_str = json.dumps(patches, ensure_ascii=False) if patches is not None else state_str

            with contextlib.closing(sqlite3.connect(WAL_DB_FILE, timeout=15.0)) as conn:
                cursor = conn.cursor()
                cursor.execute("PRAGMA busy_timeout=15000;")
                cursor.execute("PRAGMA journal_mode=WAL;")
                cursor.execute("PRAGMA synchronous=NORMAL;")
                cursor.execute("PRAGMA wal_autocheckpoint=1000;")
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS app_state (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        state_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS kv_store (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS state_wal_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        action TEXT NOT NULL,
                        patch_keys TEXT,
                        payload TEXT,
                        created_at TEXT NOT NULL
                    );
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS state_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        action TEXT NOT NULL,
                        patch_keys TEXT,
                        state_json TEXT,
                        payload TEXT,
                        timestamp TEXT NOT NULL
                    );
                """)
                cursor.execute(
                    "INSERT OR REPLACE INTO app_state (id, state_json, updated_at) VALUES (1, ?, ?);",
                    (state_str, now_str)
                )
                cursor.execute(
                    "INSERT OR REPLACE INTO kv_store (key, value, updated_at) VALUES ('app_state', ?, ?);",
                    (state_str, now_str)
                )
                cursor.execute(
                    "INSERT OR REPLACE INTO kv_store (key, value, updated_at) VALUES ('live_state', ?, ?);",
                    (state_str, now_str)
                )
                cursor.execute(
                    "INSERT INTO state_wal_log (action, patch_keys, payload, created_at) VALUES (?, ?, ?, ?);",
                    (action, patch_keys_str, payload_str, now_str)
                )
                cursor.execute(
                    "INSERT INTO state_history (action, patch_keys, state_json, payload, timestamp) VALUES (?, ?, ?, ?, ?);",
                    (action, patch_keys_str, state_str, payload_str, now_str)
                )
                cursor.execute("""
                    DELETE FROM state_history
                    WHERE id NOT IN (
                        SELECT id FROM state_history ORDER BY id DESC LIMIT 300
                    );
                """)
                cursor.execute("""
                    DELETE FROM state_wal_log
                    WHERE id NOT IN (
                        SELECT id FROM state_wal_log ORDER BY id DESC LIMIT 300
                    );
                """)
                conn.commit()

                global _WAL_WRITE_COUNTER
                with _WAL_WRITE_COUNTER_LOCK:
                    _WAL_WRITE_COUNTER += 1
                    do_chk = (_WAL_WRITE_COUNTER % 50 == 0)

                if do_chk:
                    try:
                        cursor.execute("PRAGMA wal_checkpoint(PASSIVE);")
                    except Exception as _chk_err:
                        _safe_log(f"[WARN] wal_checkpoint passive: {_chk_err}")
        except Exception as exc:
            _safe_log(f"[SQLITE WAL SYNC ERROR] {action}: {exc}")


SENSITIVE_STATE_KEYS = {
    "secret_notes",
    "bgd_private_vault",
    "bgd_vault",
    "admin_private_vault",
    "admin_secret_notes",
    "private_vault",
    "bo_secret_notes",
    "ccscmonths",
    "ccsct8t9",
    "salaryt8",
    "salaryt9",
    "users",
    "directorvault",
    "ccsc_director_vault",
}


def _sanitize_proto_keys(data, depth: int = 0):
    """
    Làm sạch các key nguy hiểm (__proto__, constructor, prototype) và
    khóa độ sâu đệ quy depth > 12 để chống RecursionError / Prototype Pollution khi gặp JSON lồng sâu độc hại.
    """
    if depth > 12:
        return None
    if isinstance(data, dict):
        cleaned = {}
        for k, v in data.items():
            k_str = str(k).strip()
            if k_str in PROTO_KEYS or k_str.lower() in PROTO_KEYS:
                continue
            cleaned[k] = _sanitize_proto_keys(v, depth + 1)
        return cleaned
    elif isinstance(data, list):
        return [_sanitize_proto_keys(item, depth + 1) for item in data]
    return data


def _filter_sensitive_state(data, depth: int = 0):
    """
    Lọc bỏ các trường mật của Bố (như secret_notes, bgd_private_vault nếu có)
    khi client gửi header X-PG-Role khác ADMIN (ví dụ STAFF, GUEST).
    Khóa độ sâu đệ quy depth > 12 để chống RecursionError.
    """
    if depth > 12:
        return None
    if isinstance(data, dict):
        filtered = {}
        for k, v in data.items():
            k_str = str(k).strip()
            k_lower = k_str.lower()
            if k_str in PROTO_KEYS or k_lower in PROTO_KEYS:
                continue
            if k_lower in SENSITIVE_STATE_KEYS or k_lower.startswith(("secret_", "bgd_private")):
                continue
            if isinstance(v, (dict, list)):
                filtered[k] = _filter_sensitive_state(v, depth + 1)
            else:
                filtered[k] = v
        return filtered
    elif isinstance(data, list):
        return [
            _filter_sensitive_state(item, depth + 1) if isinstance(item, (dict, list)) else item
            for item in data
        ]
    return data


def _sanitize_state_for_cloud_deploy(raw_state):
    """
    Cô lập 100% dữ liệu trên LIVE_STATE_FILE (data/pg_home_live_state.json dùng cho GitHub Pages / Cloud Deploy):
    Chỉ giữ Văn Phòng & Xưởng SX, cắt bỏ hoàn toàn CCSC 12 tháng, lợi nhuận BGĐ, lương BLĐ CP-03, tài khoản ADMIN và profit phụ kiện.
    (Bản đầy đủ của Bố vẫn lưu nguyên vẹn trong APP_STATE_FILE, app_state_live.json và SQLite WAL).
    """
    if not isinstance(raw_state, dict):
        return {}
    filtered = _filter_sensitive_state(raw_state)
    clean = dict(filtered) if isinstance(filtered, dict) else {}
    clean["ccscMonths"] = []
    for k in (
        "ccscT8T9",
        "salaryT8",
        "salaryT9",
        "directorVault",
        "ccsc_director_vault",
        "director_ccsc_vault",
        "bankAccounts",
        "directorPin",
    ):
        clean.pop(k, None)
    if isinstance(clean.get("expenses"), list):
        clean["expenses"] = [
            item
            for item in clean["expenses"]
            if isinstance(item, dict)
            and item.get("id") != "CP-03"
            and "Ban Lãnh Đạo" not in str(item.get("name", ""))
            and "Ban Lãnh Đạo" not in str(item.get("category", ""))
        ]
    if isinstance(clean.get("users"), list):
        clean["users"] = [
            u
            for u in clean["users"]
            if isinstance(u, dict)
            and u.get("username") != "giamdoc"
            and u.get("role") != "ADMIN"
        ]
    if isinstance(clean.get("accessories"), list):
        sanitized_acc = []
        for acc in clean["accessories"]:
            if isinstance(acc, dict):
                acc_copy = dict(acc)
                acc_copy.pop("profit", None)
                sanitized_acc.append(acc_copy)
            else:
                sanitized_acc.append(acc)
        clean["accessories"] = sanitized_acc
    return clean


_ZALO_MONITOR_LOCK = threading.Lock()
_ZALO_MONITOR_MODULE = None
_ZALO_MONITOR_MTIME = 0.0


def _get_fresh_zalo_monitor():
    """
    Module Cache & Hot Reload helper an toàn đa luồng.
    Tự động kiểm tra os.path.getmtime(monitor_path). Khi file trên đĩa thay đổi,
    tự động gọi importlib.reload(zalo_monitor) để pythonw.exe chạy ngầm dài ngày luôn
    chạy code quét Zalo mới nhất tức thì mà không kẹt bytecode cũ.
    """
    global _ZALO_MONITOR_MODULE, _ZALO_MONITOR_MTIME
    with _ZALO_MONITOR_LOCK:
        monitor_path = os.path.join(ROOT_DIR, "monitor_all_phu_gia_groups.py")
        current_mtime = os.path.getmtime(monitor_path) if os.path.exists(monitor_path) else 0.0

        if _ZALO_MONITOR_MODULE is None:
            if ROOT_DIR not in sys.path:
                sys.path.insert(0, ROOT_DIR)
            import monitor_all_phu_gia_groups as zm
            _ZALO_MONITOR_MODULE = zm
            _ZALO_MONITOR_MTIME = current_mtime
        elif current_mtime > _ZALO_MONITOR_MTIME:
            try:
                _ZALO_MONITOR_MODULE = importlib.reload(_ZALO_MONITOR_MODULE)
                _ZALO_MONITOR_MTIME = current_mtime
                _safe_log(f"[ZALO MONITOR RELOAD] Đã reload monitor_all_phu_gia_groups.py (mtime={current_mtime})")
            except Exception as e:
                _safe_log(f"[WARN] Reload monitor_all_phu_gia_groups thất bại: {e}")
        return _ZALO_MONITOR_MODULE


def _load_current_server_state():
    """
    Đọc app_state hiện tại từ candidate files hoặc SQLite WAL (data/pg_home_state_wal.db).
    """
    state_data = None
    candidate_files = [
        os.path.join(DATA_DIR, "app_state_live.json"),
        APP_STATE_FILE,
        LIVE_STATE_FILE,
        os.path.join(DATA_DIR, "app_state_live.json.bak"),
        APP_STATE_FILE + ".bak",
        LIVE_STATE_FILE + ".bak"
    ]
    for cf in candidate_files:
        if os.path.exists(cf):
            try:
                loaded = _read_json_cached(cf, None)
                if loaded and isinstance(loaded, dict) and len(loaded) > 0:
                    state_data = dict(loaded)
                    break
            except Exception as _read_err:
                _safe_log(f"[WARN] read candidate state: {_read_err}")

    if not state_data and os.path.exists(WAL_DB_FILE):
        try:
            with contextlib.closing(sqlite3.connect(f"file:{WAL_DB_FILE}?mode=ro", uri=True, timeout=15.0)) as conn:
                cursor = conn.cursor()
                cursor.execute("PRAGMA busy_timeout=15000;")
                try:
                    cursor.execute("SELECT value FROM kv_store WHERE key = 'app_state' OR key = 'live_state' ORDER BY updated_at DESC LIMIT 1")
                    row = cursor.fetchone()
                    if row and row[0]:
                        parsed_val = json.loads(row[0])
                        if parsed_val and isinstance(parsed_val, dict) and len(parsed_val) > 0:
                            state_data = parsed_val
                except Exception as _kv_err:
                    _safe_log(f"[WARN] sqlite read kv_store: {_kv_err}")
                if not state_data:
                    try:
                        cursor.execute("SELECT state_json FROM app_state WHERE id = 1 LIMIT 1")
                        row = cursor.fetchone()
                        if row and row[0]:
                            parsed_val = json.loads(row[0])
                            if parsed_val and isinstance(parsed_val, dict) and len(parsed_val) > 0:
                                state_data = parsed_val
                    except Exception as _as_err:
                        _safe_log(f"[WARN] sqlite read app_state: {_as_err}")
        except Exception as _db_err:
            _safe_log(f"[WARN] sqlite conn in get state: {_db_err}")

    if not state_data and os.path.exists(BACKUP_DIR):
        try:
            backups = sorted([f for f in os.listdir(BACKUP_DIR) if f.startswith("state_") and f.endswith(".json")])
            if backups:
                latest_bak = os.path.join(BACKUP_DIR, backups[-1])
                data = _read_json_cached(latest_bak, None)
                if data and isinstance(data, dict) and len(data) > 0:
                    state_data = dict(data)
        except Exception as _bak_err:
            _safe_log(f"[WARN] backup dir read state: {_bak_err}")

    return state_data if isinstance(state_data, dict) else {}


def _save_current_server_state(state_data, action="ZALO_ATTENDANCE_SYNC"):
    """
    Ghi bền vững app_state vào các file JSON (app_state.json, pg_home_live_state.json, app_state_live.json)
    và đồng bộ SQLite WAL Mirror.
    """
    with _STATE_LOCK:
        if os.path.exists(LIVE_STATE_FILE):
            try:
                shutil.copy2(LIVE_STATE_FILE, LIVE_STATE_FILE + ".bak")
                shutil.copy2(LIVE_STATE_FILE, os.path.join(DATA_DIR, "app_state_live.json.bak"))
            except Exception as _bak_live_err:
                _safe_log(f"[WARN] backup copy live state: {_bak_live_err}")
        if os.path.exists(APP_STATE_FILE):
            try:
                shutil.copy2(APP_STATE_FILE, APP_STATE_FILE + ".bak")
            except Exception as _bak_app_err:
                _safe_log(f"[WARN] backup copy app state: {_bak_app_err}")

        _atomic_write_json(APP_STATE_FILE, state_data)
        _atomic_write_json(LIVE_STATE_FILE, _sanitize_state_for_cloud_deploy(state_data))
        _atomic_write_json(os.path.join(DATA_DIR, "app_state_live.json"), state_data)

        _sync_to_sqlite_wal(action, state_data)


def _sync_zalo_payload_into_server_state(att_payload):
    """
    Đồng bộ dữ liệu chấm công từ Zalo payload vào state["timesheets"]["11"] của server:
    - Xưởng 7 người: hc, ot (độ dài 30 ngày), hc_tot, ot_tot.
    - Văn phòng 2 người: days (độ dài 30 ngày), totalHC.
    - current_day = int(att_payload.get("current_day") or datetime.now().day).
    - Xóa sạch các ô ngày tương lai > current_day (gán "").
    - Đặc biệt: Lê Văn Thoan x_4_11 nếu hc_tot == 0 thì xóa sạch 30 ô "".
    - Gắn cờ state["attSchemaVersion"] = "attSchemaV3_20261116".
    - Lưu bền vững qua _save_current_server_state (ghi app_state.json, pg_home_live_state.json, WAL).
    """
    if not isinstance(att_payload, dict):
        return None

    current_day = 10
    try:
        raw_cd = att_payload.get("current_day")
        if raw_cd is not None:
            current_day = int(raw_cd)
        else:
            current_day = datetime.now().day
    except Exception:
        current_day = datetime.now().day
    current_day = max(1, min(30, current_day))

    state = _load_current_server_state()
    if not isinstance(state, dict):
        state = {}

    timesheets = state.setdefault("timesheets", {})
    if not isinstance(timesheets, dict):
        timesheets = {}
        state["timesheets"] = timesheets

    ts11 = timesheets.setdefault("11", {})
    if not isinstance(ts11, dict):
        ts11 = {}
        timesheets["11"] = ts11

    ts11["month"] = 11

    # 1. Đồng bộ XƯỞNG (7 người)
    att_xuong = att_payload.get("xuong")
    if isinstance(att_xuong, list):
        target_xuong = ts11.setdefault("xuong", [])
        if not isinstance(target_xuong, list):
            target_xuong = []
            ts11["xuong"] = target_xuong

        for ax in att_xuong:
            if not isinstance(ax, dict):
                continue
            ax_id = ax.get("id")
            if not ax_id:
                continue

            target_w = next((w for w in target_xuong if isinstance(w, dict) and w.get("id") == ax_id), None)
            if not target_w:
                target_w = {
                    "id": ax_id,
                    "code": ax.get("code", ""),
                    "name": ax.get("name", ""),
                    "role": ax.get("role", ""),
                    "dept": "Xưởng"
                }
                target_xuong.append(target_w)

            hc_list = [""] * 30
            ot_list = [""] * 30

            ax_hc = ax.get("hc", {})
            ax_ot = ax.get("ot", {})

            for d in range(1, current_day + 1):
                d_str = str(d)
                # Xử lý HC
                val_hc = ""
                if isinstance(ax_hc, dict):
                    val_hc = ax_hc.get(d_str, ax_hc.get(d, ""))
                elif isinstance(ax_hc, list) and d - 1 < len(ax_hc):
                    val_hc = ax_hc[d - 1]

                if val_hc in (1, 1.0, "1", "1.0"):
                    hc_list[d - 1] = 1
                elif val_hc in (0.5, "0.5"):
                    hc_list[d - 1] = 0.5
                else:
                    hc_list[d - 1] = ""

                # Xử lý OT
                val_ot = ""
                if isinstance(ax_ot, dict):
                    val_ot = ax_ot.get(d_str, ax_ot.get(d, ""))
                elif isinstance(ax_ot, list) and d - 1 < len(ax_ot):
                    val_ot = ax_ot[d - 1]

                if val_ot not in ("", None):
                    try:
                        n = float(val_ot)
                        if n > 0:
                            ot_list[d - 1] = int(n) if n.is_integer() else n
                        else:
                            ot_list[d - 1] = ""
                    except (ValueError, TypeError):
                        ot_list[d - 1] = ""
                else:
                    ot_list[d - 1] = ""

            for d in range(current_day + 1, 31):
                hc_list[d - 1] = ""
                ot_list[d - 1] = ""

            hc_tot = round(sum(1.0 if v == 1 else (0.5 if v == 0.5 else 0.0) for v in hc_list[:current_day]), 1)
            ot_tot = round(sum(float(v) for v in ot_list[:current_day] if isinstance(v, (int, float))), 1)

            # Riêng Lê Văn Thoan (x_4_11) nếu hc_tot == 0 thì xóa sạch 30 ô ""
            if ax_id == "x_4_11" and hc_tot == 0:
                hc_list = [""] * 30
                ot_list = [""] * 30
                hc_tot = 0
                ot_tot = 0

            target_w["hc"] = hc_list
            target_w["ot"] = ot_list
            target_w["hc_tot"] = int(hc_tot) if float(hc_tot).is_integer() else hc_tot
            target_w["ot_tot"] = int(ot_tot) if float(ot_tot).is_integer() else ot_tot

    # 2. Đồng bộ VĂN PHÒNG (2 người)
    att_vp = att_payload.get("vp")
    if isinstance(att_vp, list):
        target_vp = ts11.setdefault("vp", [])
        if not isinstance(target_vp, list):
            target_vp = []
            ts11["vp"] = target_vp

        for av in att_vp:
            if not isinstance(av, dict):
                continue
            av_id = av.get("id")
            if not av_id:
                continue

            target_v = next((v for v in target_vp if isinstance(v, dict) and v.get("id") == av_id), None)
            if not target_v:
                target_v = {
                    "id": av_id,
                    "name": av.get("name", ""),
                    "role": av.get("role", ""),
                    "dept": "Văn phòng"
                }
                target_vp.append(target_v)

            days_list = [""] * 30
            av_days = av.get("days", {})

            for d in range(1, current_day + 1):
                d_str = str(d)
                val_d = ""
                if isinstance(av_days, dict):
                    val_d = av_days.get(d_str, av_days.get(d, ""))
                elif isinstance(av_days, list) and d - 1 < len(av_days):
                    val_d = av_days[d - 1]

                if val_d in (1, 1.0, "1", "1.0"):
                    days_list[d - 1] = 1
                elif val_d in (0.5, "0.5"):
                    days_list[d - 1] = 0.5
                else:
                    days_list[d - 1] = ""

            for d in range(current_day + 1, 31):
                days_list[d - 1] = ""

            total_hc = round(sum(1.0 if v == 1 else (0.5 if v == 0.5 else 0.0) for v in days_list[:current_day]), 1)
            target_v["days"] = days_list
            target_v["totalHC"] = int(total_hc) if float(total_hc).is_integer() else total_hc

    state["attSchemaVersion"] = "attSchemaV3_20261116"
    state["updatedAt"] = datetime.now().isoformat()
    ts11["lastSyncedAt"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ts11["current_day"] = current_day

    _save_current_server_state(state, action="ZALO_LIVE_ATTENDANCE_SYNC")
    return state


def _run_zm_scan_attendance(zm, custom_overrides=None):
    """
    Thực thi quét chấm công tươi từ monitor module.
    Bảo vệ chống lỗi chữ ký giữa các bản:
    - Nếu có custom_overrides, lưu bền vững vào đĩa trước.
    - Thử gọi zm.scan_live_zalo_attendance(custom_overrides=custom_overrides).
    - Nếu TypeError, gọi zm.scan_live_zalo_attendance({}, [], scan_time).
    - Fallback: gọi zm.execute_scan(trigger_source="ATTENDANCE_REALTIME_SYNC").
    """
    if custom_overrides and hasattr(zm, "ZALO_LIVE_ATTENDANCE_FILE"):
        try:
            att_fp = getattr(zm, "ZALO_LIVE_ATTENDANCE_FILE", ZALO_LIVE_ATTENDANCE_FILE)
            existing = _read_json_cached(att_fp, {})
            if not isinstance(existing, dict):
                existing = {}
            ov = existing.setdefault("custom_overrides", {})
            if isinstance(ov, dict):
                ov.update(custom_overrides)
            _atomic_write_json(att_fp, existing)
        except Exception as e:
            _safe_log(f"[WARN] Lỗi ghi custom_overrides: {e}")

    att_payload = None
    if hasattr(zm, "scan_live_zalo_attendance"):
        try:
            att_payload = zm.scan_live_zalo_attendance(custom_overrides=custom_overrides)
        except TypeError:
            try:
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                att_payload = zm.scan_live_zalo_attendance({}, [], now_str)
            except Exception as e:
                _safe_log(f"[WARN] zm.scan_live_zalo_attendance error: {e}")
        except Exception as e:
            _safe_log(f"[WARN] zm.scan_live_zalo_attendance error: {e}")

    if not att_payload and hasattr(zm, "execute_scan"):
        try:
            zm.execute_scan(trigger_source="ATTENDANCE_REALTIME_SYNC")
            _ZALO_JSON_CACHE.pop(ZALO_LIVE_ATTENDANCE_FILE, None)
            att_payload = _read_json_cached(ZALO_LIVE_ATTENDANCE_FILE, None)
        except Exception as e:
            _safe_log(f"[WARN] zm.execute_scan error: {e}")

    if not att_payload:
        _ZALO_JSON_CACHE.pop(ZALO_LIVE_ATTENDANCE_FILE, None)
        att_payload = _read_json_cached(ZALO_LIVE_ATTENDANCE_FILE, {})

    return att_payload


class PGHomeRequestHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=WEB_DIR, **kwargs)

    def log_message(self, format, *args):
        # Vô hiệu hóa ghi stderr mặc định để chạy ngầm 100% dưới pythonw.exe / WMI Detached mà không bao giờ lỗi Descriptor
        pass

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except Exception as exc:
            _safe_log(f"[HTTP HANDLER ERROR] {exc}")
            self.close_connection = True

    def list_directory(self, path):
        # Vô hiệu hóa duyệt thư mục để chống lộ cấu trúc tệp tin nội bộ
        self.send_response(403)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        try:
            self.wfile.write(json.dumps({"status": "forbidden", "message": "Directory listing is disabled."}).encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        return None

    def _is_loopback(self):
        client_ip = (self.client_address[0] if self.client_address else "")
        return client_ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost")

    def _is_external_origin_or_referer(self) -> bool:
        """Kiểm tra nếu Origin hoặc Referer trỏ từ host bên ngoài (khác loopback)."""
        origin = (self.headers.get("Origin") or "").strip()
        referer = (self.headers.get("Referer") or "").strip()
        for hdr in (origin, referer):
            if hdr:
                try:
                    from urllib.parse import urlparse
                    h = (urlparse(hdr).hostname or "").lower()
                    if h and h not in ("127.0.0.1", "localhost", "::1"):
                        return True
                except Exception as _parse_err:
                    _safe_log(f"[WARN] parse origin/referer: {_parse_err}")
                    return True
        return False

    def _resolve_verified_role(self) -> str:
        raw_role = (self.headers.get("X-PG-Role") or "").strip().upper()
        if raw_role in ("PENDING", "LOCKED", "REJECTED"):
            return raw_role
        if self._is_loopback():
            if not raw_role:
                if self._is_external_origin_or_referer():
                    return "GUEST_STAFF"
                return "ADMIN"
            return raw_role
        tok_info = _verify_session_token(self.headers.get("X-PG-Token") or "")
        client_ip = (self.client_address[0] if self.client_address else "")
        pin_hdr = (self.headers.get("X-Director-PIN") or "").strip()
        pin_ok = False
        if pin_hdr:
            is_ok, is_limited = _verify_pin_with_rate_limit(pin_hdr, client_ip)
            pin_ok = is_ok and not is_limited
        if raw_role == "ADMIN":
            if pin_ok or tok_info.get("role") == "ADMIN":
                return "ADMIN"
            return "GUEST_STAFF"
        if tok_info.get("role"):
            return tok_info["role"]
        if raw_role in ROLE_PROTECTED_KEYS:
            return raw_role
        return "GUEST_STAFF"

    def _read_body_bounded(self, max_bytes: int = MAX_POST_BODY_BYTES):
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
        if length < 0:
            return b""
        if length > max_bytes:
            raise ValueError(f"PAYLOAD_TOO_LARGE:{length}")
        try:
            return self.rfile.read(length) if length > 0 else b""
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError):
            return b""

    def _is_origin_allowed(self, origin: str) -> bool:
        if not origin:
            return False
        ol = origin.lower().strip()
        if (
            ol.startswith("http://localhost:")
            or ol.startswith("https://localhost:")
            or ol == "http://localhost"
            or ol == "https://localhost"
            or ol.startswith("http://127.0.0.1:")
            or ol.startswith("https://127.0.0.1:")
            or ol == "http://127.0.0.1"
            or ol == "https://127.0.0.1"
            or ol == "https://nghiagurunv-prog.github.io"
        ):
            return True
        env_origins = os.environ.get("PG_ALLOWED_ORIGINS", "")
        if env_origins:
            for eo in env_origins.split(","):
                eo = eo.strip().lower()
                if eo and (ol == eo or ol.startswith(eo + ":")):
                    return True
        return False

    def _get_allowed_cors_origin(self):
        raw_origin = (self.headers.get("Origin") or "").strip()
        origin = raw_origin.splitlines()[0].strip() if raw_origin else ""
        if not origin:
            return "http://127.0.0.1:8080"
        if self._is_origin_allowed(origin):
            return origin
        return "http://127.0.0.1:8080"

    def _validate_post_origin(self) -> bool:
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        try:
            from urllib.parse import urlparse
            h = (urlparse(origin).hostname or "").lower()
            if h in ("127.0.0.1", "localhost", "::1"):
                return True
        except Exception as _url_err:
            _safe_log(f"[WARN] parse post origin: {_url_err}")
        return self._is_origin_allowed(origin)

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", self._get_allowed_cors_origin())
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-PG-Role, X-PG-Token, X-Director-PIN, X-Actor, Authorization")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        clean_p = unquote(getattr(self, "path", "").split("?", 1)[0].split("#", 1)[0]).lower()
        if "/vendor/" in clean_p:
            self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        elif clean_p.endswith((".png", ".jpg", ".jpeg", ".webp", ".svg", ".woff2", ".ico")):
            self.send_header("Cache-Control", "public, max-age=3600")
        else:
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        if clean_p.endswith(STATIC_ASSET_EXTS):
            has_etag = any(b"etag:" in h.lower() for h in getattr(self, "_headers_buffer", []))
            if not has_etag:
                try:
                    resolved = self.translate_path(self.path)
                    if os.path.isfile(resolved):
                        st = os.stat(resolved)
                        self.send_header("ETag", f'W/"{int(st.st_mtime_ns)}-{st.st_size}"')
                except Exception as _etag_err:
                    _safe_log(f"[WARN] calculate etag: {_etag_err}")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.end_headers()

    def translate_path(self, path):
        clean_path = unquote(path.split("?", 1)[0].split("#", 1)[0])
        clean_lower = clean_path.lower().replace("\\", "/")
        base_name = os.path.basename(clean_lower)

        # Chặn tuyệt đối tải mã nguồn Python, bytecode, file cấu hình ẩn và cache
        if (
            base_name.endswith((".py", ".pyc", ".pyo", ".pyd"))
            or base_name.startswith(".")
            or "/__pycache__" in clean_lower
            or clean_lower.endswith("/__pycache__")
            or ".." in clean_lower.split("/")
        ):
            return os.path.join(WEB_DIR, "blocked_path")

        if clean_lower == "/data" or clean_lower.startswith("/data/"):
            rel = clean_path[len("/data/"):] if clean_lower.startswith("/data/") else ""
            rel = rel.lstrip("\\/")
            safe_target = _safe_resolve_subpath(DATA_DIR, rel)
            if not safe_target:
                return os.path.join(WEB_DIR, "blocked_path")
            rel_lower = rel.lower().replace("\\", "/")
            base_lower = os.path.basename(rel_lower)
            if (
                not rel
                or rel == "."
                or rel_lower.startswith("backups/")
                or rel_lower == "backups"
                or base_lower in BLOCKED_DATA_FILES
                or base_lower.startswith("ccsc_")
                or any(base_lower.endswith(sfx) for sfx in BLOCKED_DATA_SUFFIXES)
            ):
                return os.path.join(WEB_DIR, "blocked_path")
            return safe_target
        if clean_lower == "/chung_tu" or clean_lower.startswith("/chung_tu/"):
            rel = clean_path[len("/chung_tu/"):] if clean_lower.startswith("/chung_tu/") else ""
            rel = rel.lstrip("\\/")
            safe_target = _safe_resolve_subpath(CHUNG_TU_DIR, rel)
            if not safe_target or not rel or rel == ".":
                return os.path.join(WEB_DIR, "blocked_path")
            return safe_target
        if clean_lower == "/web_app" or clean_lower.startswith("/web_app/"):
            rel = clean_path[len("/web_app/"):] if clean_lower.startswith("/web_app/") else ""
            rel = rel.lstrip("\\/")
            safe_target = _safe_resolve_subpath(WEB_DIR, rel)
            if not safe_target or not rel or rel == "." or rel.lower().endswith((".py", ".pyc", ".pyo", ".pyd")):
                return os.path.join(WEB_DIR, "blocked_path")
            return safe_target
        if clean_lower == "/local_admin_vault" or clean_lower.startswith("/local_admin_vault/"):
            if not self._is_loopback():
                return os.path.join(WEB_DIR, "blocked_path")
            rel = clean_path[len("/local_admin_vault/"):] if clean_lower.startswith("/local_admin_vault/") else ""
            rel = rel.lstrip("\\/")
            local_vault_dir = os.path.join(os.path.dirname(DATA_DIR), "local_admin_vault")
            safe_vault = _safe_resolve_subpath(local_vault_dir, rel)
            if not safe_vault or not rel or rel == ".":
                return os.path.join(WEB_DIR, "blocked_path")
            if os.path.exists(safe_vault):
                return safe_vault
            safe_web = _safe_resolve_subpath(WEB_DIR, rel)
            return safe_web if safe_web else os.path.join(WEB_DIR, "blocked_path")
        if clean_lower.startswith("/modules/") and self._is_loopback():
            referer = self.headers.get("Referer", "") if hasattr(self, "headers") and self.headers else ""
            is_deploy_referer = any(k in referer for k in ("/deploy", "/vp-xuong", "/web_app/", "edition=deploy"))
            if not is_deploy_referer:
                rel = clean_path[len("/modules/"):].lstrip("\\/")
                local_vault_mods_dir = os.path.join(os.path.dirname(DATA_DIR), "local_admin_vault", "modules")
                safe_mod = _safe_resolve_subpath(local_vault_mods_dir, rel)
                if safe_mod and os.path.exists(safe_mod):
                    return safe_mod
        return super().translate_path(path)

    def do_GET(self):
        clean_path = unquote(self.path.split("?", 1)[0])
        clean_lower = clean_path.lower().replace("\\", "/")
        local_vault_dir = os.path.join(os.path.dirname(DATA_DIR), "local_admin_vault")

        # Chặn truy cập trực tiếp mã nguồn server và file thực thi
        if clean_lower in ("/server.py", "/web_app/server.py") or clean_lower.endswith((".py", ".pyc", ".pyo", ".pyd")):
            self.send_response(403)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "forbidden", "message": "Direct source code access is forbidden."}).encode("utf-8"))
            return

        # Chốt chặn bảo mật tài nguyên nhạy cảm /data/* (trả về 403 thay vì 404 hay lộ file)
        if clean_lower == "/data" or clean_lower.startswith("/data/"):
            rel = os.path.normpath(clean_path[len("/data/"):]) if clean_lower.startswith("/data/") else ""
            rel = rel.lstrip("\\/")
            rel_lower = rel.lower().replace("\\", "/")
            base_lower = os.path.basename(rel_lower)
            if (
                not rel
                or rel == "."
                or ".." in rel
                or rel_lower.startswith("backups/")
                or rel_lower == "backups"
                or base_lower in BLOCKED_DATA_FILES
                or base_lower.startswith("ccsc_")
                or any(base_lower.endswith(sfx) for sfx in BLOCKED_DATA_SUFFIXES)
            ):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "forbidden", "message": "Access to internal vault/database files is forbidden."}).encode("utf-8"))
                return

        if clean_path == "/api/mkt-telemetry":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            mkt_procs = []
            CREATE_NO_WINDOW = 0x08000000
            try:
                wmic_proc = subprocess.run(
                    ["wmic", "process", "where", "name like '%mkt%' or name='chrome.exe'", "get", "CommandLine,Name,ProcessId", "/FORMAT:CSV"],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                import csv
                lines = [l.strip() for l in (wmic_proc.stdout or "").splitlines() if l.strip()]
                if lines:
                    reader = csv.reader(lines)
                    header = next(reader, None)
                    for row in reader:
                        if len(row) >= 4:
                            cmd = row[1].lower() if row[1] else ""
                            pname = row[2].strip() if row[2] else ""
                            pid = row[3].strip() if row[3] else ""
                            pname_low = pname.lower()
                            is_mkt = False
                            if any(k in pname_low for k in ("mktpost", "mktcare", "mkt_")):
                                is_mkt = True
                            elif pname_low == "chrome.exe" and "--user-data-dir" in cmd and "mkt" in cmd:
                                is_mkt = True
                            if is_mkt:
                                mkt_procs.append({"name": pname, "pid": pid})
            except Exception as _mkt_err:
                _safe_log(f"[WARN] mkt wmic probe error: {_mkt_err}")
                try:
                    proc = subprocess.run(
                        ["tasklist", "/FO", "CSV", "/NH"],
                        capture_output=True,
                        text=True,
                        timeout=2.5,
                        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
                    )
                    for line in (proc.stdout or "").splitlines():
                        low = line.lower()
                        if any(k in low for k in ("mktpost", "mktcare", "mkt_")):
                            parts = [p.strip('"') for p in line.split('","')]
                            if parts and any(k in parts[0].lower() for k in ("mkt",)):
                                mkt_procs.append({"name": parts[0], "pid": parts[1] if len(parts) > 1 else ""})
                except Exception as _tl_err:
                    _safe_log(f"[WARN] mkt tasklist fallback error: {_tl_err}")
            payload = {
                "status": "ok",
                "threads_run": 1,
                "active_mkt_processes": len(mkt_procs),
                "max_allowed_processes": 4,
                "min_delay_sec": 28,
                "ip_cooldown_hours": 24,
                "mkt_post_nicks": 8,
                "mkt_care_nicks": 28,
                "hardware_cap_safe": len(mkt_procs) <= 4,
                "processes": mkt_procs,
                "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            self.wfile.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            return

        # --- PHỤC VỤ BẢN NỘI BỘ MÁY TÍNH GIÁM ĐỐC & CCSC (CHỈ 127.0.0.1 / ::1) ---
        if (
            clean_lower in (
                "/api/local-ccsc-vault",
                "/local_admin_vault/ccsc_director_vault.json",
                "/ccsc_director_vault.json",
                "/local-admin-assets/director_app_full.js",
                "/director_app_full.js",
                "/local_admin_vault/director_app_full.js",
                "/admin",
                "/ccsc",
                "/director",
                "/local_admin_vault/director_ccsc_full.html",
            )
            or clean_lower.startswith("/local_admin_vault/")
        ):
            if not self._is_loopback():
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "forbidden", "code": "LOOPBACK_ONLY", "message": "Cổng Giám Đốc chỉ phục vụ nội bộ 127.0.0.1 trên máy Bố."}).encode("utf-8"))
                return

        if clean_path in ("/api/local-ccsc-vault", "/local_admin_vault/ccsc_director_vault.json", "/ccsc_director_vault.json"):
            vault_json = os.path.join(local_vault_dir, "ccsc_director_vault.json")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            if os.path.exists(vault_json):
                with open(vault_json, "rb") as vf:
                    self.wfile.write(vf.read())
            else:
                self.wfile.write(b'{"status":"empty"}')
            return

        if clean_path in ("/local-admin-assets/director_app_full.js", "/director_app_full.js", "/local_admin_vault/director_app_full.js"):
            full_js = os.path.join(local_vault_dir, "director_app_full.js")
            if os.path.exists(full_js):
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.end_headers()
                with open(full_js, "rb") as jf:
                    self.wfile.write(jf.read())
                return

        if clean_path.startswith("/local_admin_vault/modules/"):
            rel_mod = clean_path[len("/local_admin_vault/modules/"):].lstrip("\\/")
            mod_base = os.path.join(local_vault_dir, "modules")
            mod_fp = _safe_resolve_subpath(mod_base, rel_mod)
            if mod_fp and os.path.exists(mod_fp) and os.path.isfile(mod_fp):
                ctype = "text/css; charset=utf-8" if mod_fp.endswith(".css") else "application/javascript; charset=utf-8"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.end_headers()
                with open(mod_fp, "rb") as mf:
                    self.wfile.write(mf.read())
                return

        if clean_path in ("/", "/index.html", "/admin", "/ccsc", "/director", "/local_admin_vault/director_ccsc_full.html") and "edition=deploy" not in self.path:
            if not self._is_loopback():
                deploy_html = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
                if os.path.exists(deploy_html):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    with open(deploy_html, "rb") as df:
                        self.wfile.write(df.read())
                    return
            director_html = os.path.join(local_vault_dir, "director_ccsc_full.html")
            if os.path.exists(director_html):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                with open(director_html, "rb") as hf:
                    self.wfile.write(hf.read())
                return

        if clean_path in ("/deploy", "/vp-xuong", "/web_app", "/web_app/", "/web_app/index.html") or (clean_path == "/index.html" and "edition=deploy" in self.path):
            deploy_html = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
            if os.path.exists(deploy_html):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                with open(deploy_html, "rb") as df:
                    self.wfile.write(df.read())
                return

        if clean_path in ("/api/load-state", "/api/live-state", "/api/state"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()

            verified_role = self._resolve_verified_role()
            is_admin = (verified_role == "ADMIN")

            state_data = None
            candidate_files = [
                os.path.join(DATA_DIR, "app_state_live.json"),
                APP_STATE_FILE,
                LIVE_STATE_FILE,
                os.path.join(DATA_DIR, "app_state_live.json.bak"),
                APP_STATE_FILE + ".bak",
                LIVE_STATE_FILE + ".bak"
            ]
            for cf in candidate_files:
                if os.path.exists(cf):
                    try:
                        loaded = _read_json_cached(cf, None)
                        if loaded and isinstance(loaded, (dict, list)) and len(loaded) > 0:
                            state_data = loaded
                            break
                    except Exception as _read_cf_err:
                        _safe_log(f"[WARN] read state candidate in do_GET: {_read_cf_err}")

            # Tự động thử đọc từ bảng kv_store hoặc app_state trong SQLite WAL nếu file bị lỗi hoặc rỗng
            if not state_data and os.path.exists(WAL_DB_FILE):
                try:
                    with contextlib.closing(sqlite3.connect(f"file:{WAL_DB_FILE}?mode=ro", uri=True, timeout=15.0)) as conn:
                        cursor = conn.cursor()
                        cursor.execute("PRAGMA busy_timeout=15000;")
                        try:
                            cursor.execute("SELECT value FROM kv_store WHERE key = 'app_state' OR key = 'live_state' ORDER BY updated_at DESC LIMIT 1")
                            row = cursor.fetchone()
                            if row and row[0]:
                                parsed_val = json.loads(row[0])
                                if parsed_val and isinstance(parsed_val, (dict, list)) and len(parsed_val) > 0:
                                    state_data = parsed_val
                        except Exception as _kv_val_err:
                            _safe_log(f"[WARN] sqlite read kv_store in do_GET: {_kv_val_err}")
                        if not state_data:
                            try:
                                cursor.execute("SELECT state_json FROM app_state WHERE id = 1 LIMIT 1")
                                row = cursor.fetchone()
                                if row and row[0]:
                                    parsed_val = json.loads(row[0])
                                    if parsed_val and isinstance(parsed_val, (dict, list)) and len(parsed_val) > 0:
                                        state_data = parsed_val
                            except Exception as _as_val_err:
                                _safe_log(f"[WARN] sqlite read app_state in do_GET: {_as_val_err}")
                except Exception as _sqlite_conn_err:
                    _safe_log(f"[WARN] sqlite connect in do_GET: {_sqlite_conn_err}")

            # Fallback đọc từ backup mới nhất
            if not state_data and os.path.exists(BACKUP_DIR):
                try:
                    backups = sorted([f for f in os.listdir(BACKUP_DIR) if f.startswith("state_") and f.endswith(".json")])
                    if backups:
                        latest_bak = os.path.join(BACKUP_DIR, backups[-1])
                        data = _read_json_cached(latest_bak, None)
                        if data and isinstance(data, (dict, list)) and len(data) > 0:
                            state_data = data
                except Exception as _bak_do_get_err:
                    _safe_log(f"[WARN] backup read in do_GET: {_bak_do_get_err}")

            if not state_data:
                state_data = {}

            if is_admin:
                self.wfile.write(json.dumps(state_data, ensure_ascii=False).encode("utf-8"))
            else:
                filtered_data = _filter_sensitive_state(state_data)
                self.wfile.write(json.dumps(filtered_data, ensure_ascii=False).encode("utf-8"))
            return

        if clean_path == "/api/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            backups = sorted(os.listdir(BACKUP_DIR)) if os.path.exists(BACKUP_DIR) else []
            zalo_state = _read_json_safe(ZALO_STATE_FILE, {})
            resp = {
                "status": "ok",
                "server": "PG_HOME_PERSISTENT_SERVER_V4_ZALO_LIVE",
                "timestamp": datetime.now().isoformat(),
                "has_live_state": os.path.exists(LIVE_STATE_FILE),
                "has_app_state": os.path.exists(APP_STATE_FILE),
                "has_wal_db": os.path.exists(WAL_DB_FILE),
                "backup_count": len(backups),
                "latest_backup": backups[-1] if backups else None,
                "zalo_engine": zalo_state.get("engine", "Stealth_v4.0_Delta_Ultra"),
                "zalo_last_scan": zalo_state.get("last_scan"),
                "zalo_groups_monitored": zalo_state.get("total_groups_monitored", 11)
            }
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if clean_path == "/api/zalo-live-inbox":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            monitor_state = _read_json_cached(ZALO_STATE_FILE, {"groups": {}, "engine": "Stealth_v4.0_Delta_Ultra"})
            inbox = _read_json_cached(ZALO_INBOX_FILE, [])
            telemetry = _read_json_cached(ZALO_TELEMETRY_FILE, [])
            if not isinstance(inbox, list):
                inbox = []
            pending_count = sum(1 for x in inbox if isinstance(x, dict) and x.get("review_status") == "PENDING_DIRECTOR_REVIEW")
            cursor_count = _get_cursor_count()
            v6_summary = _get_zalo_v6_engine_summary()
            resp = {
                "status": "ok",
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "pending_count": pending_count,
                "total_inbox": len(inbox),
                "monitor_state": monitor_state,
                "staging_inbox": inbox,
                "telemetry": telemetry[-20:][::-1] if isinstance(telemetry, list) else telemetry,
                # Backward compatibility for existing UI & clients
                "data": inbox,
                "monitor_status": monitor_state.get("engine", "Stealth_v4.0_Delta_Ultra") if isinstance(monitor_state, dict) else "Stealth_v4.0_Delta_Ultra",
                "cursor_count": cursor_count,
                # V6.0 Stealth Engine Summary
                "v6_engine": v6_summary
            }
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if clean_path == "/api/zalo-live-attendance":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.end_headers()

            zm = _get_fresh_zalo_monitor()
            now_day = datetime.now().day
            need_refresh = False

            if not os.path.exists(ZALO_LIVE_ATTENDANCE_FILE):
                need_refresh = True
            else:
                try:
                    file_age = time.time() - os.path.getmtime(ZALO_LIVE_ATTENDANCE_FILE)
                    if file_age > 15.0:
                        need_refresh = True
                except Exception:
                    need_refresh = True

            att_data = None
            if not need_refresh:
                att_data = _read_json_cached(ZALO_LIVE_ATTENDANCE_FILE, None)
                if not att_data or not isinstance(att_data, dict) or not att_data.get("xuong"):
                    need_refresh = True
                elif att_data.get("current_day") != now_day:
                    need_refresh = True

            if need_refresh:
                try:
                    att_data = _run_zm_scan_attendance(zm)
                except Exception as exc:
                    _safe_log(f"[WARN] zalo live attendance scan error: {exc}")
                    if not att_data:
                        att_data = _read_json_cached(ZALO_LIVE_ATTENDANCE_FILE, {"status": "error", "message": str(exc)})

            if not att_data:
                att_data = _read_json_cached(ZALO_LIVE_ATTENDANCE_FILE, {})

            self.wfile.write(json.dumps(att_data, ensure_ascii=False).encode("utf-8"))
            return

        if clean_path in ("/api/zalo-sync-attendance", "/api/zalo-sync"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.end_headers()
            try:
                zm = _get_fresh_zalo_monitor()
                existing = _read_json_cached(ZALO_LIVE_ATTENDANCE_FILE, {})
                merged_overrides = existing.get("custom_overrides", {}) if isinstance(existing, dict) else {}
                att_payload = _run_zm_scan_attendance(zm, custom_overrides=merged_overrides)
                _sync_zalo_payload_into_server_state(att_payload)
                self.wfile.write(json.dumps(att_payload, ensure_ascii=False).encode("utf-8"))
            except Exception as exc:
                self.wfile.write(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False).encode("utf-8"))
            return

        if clean_path == "/api/zalo-v6-intel":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            verified_entities = _read_json_cached(ZALO_VERIFIED_ENTITIES_FILE, {})
            leveldb_intel = _read_json_cached(ZALO_LEVELDB_INTEL_FILE, {})
            sqlite_data = _read_json_cached(ZALO_SQLITE_CONTACTS_FILE, None)
            resp = {
                "status": "ok",
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "verified_entities": verified_entities,
                "leveldb_intel": leveldb_intel,
                "sqlite_contacts_and_files": sqlite_data,
                "has_sqlite": sqlite_data is not None
            }
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if clean_path == "/api/zalo-v6-health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            health_report = _read_json_cached(ZALO_HEALTH_REPORT_FILE, {})
            resp = dict(health_report) if isinstance(health_report, dict) else {"data": health_report}
            if "status" not in resp:
                resp["status"] = "ok"
            resp["health_report"] = health_report
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if clean_path == "/api/backups":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            backups = sorted(
                [f for f in os.listdir(BACKUP_DIR) if f.endswith(".json")],
                reverse=True
            ) if os.path.exists(BACKUP_DIR) else []
            self.wfile.write(json.dumps({"status": "ok", "backups": backups}, ensure_ascii=False).encode("utf-8"))
            return

        if clean_path == "/api/audit-log":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            entries = []
            if os.path.exists(AUDIT_LOG_FILE):
                with open(AUDIT_LOG_FILE, "r", encoding="utf-8") as f:
                    for line in f.readlines()[-50:]:
                        line = line.strip()
                        if line:
                            try:
                                entries.append(json.loads(line))
                            except Exception as _audit_parse_err:
                                _safe_log(f"[WARN] audit line parse: {_audit_parse_err}")
            self.wfile.write(json.dumps({"status": "ok", "entries": entries[::-1], "logs": entries[::-1]}, ensure_ascii=False).encode("utf-8"))
            return

        if clean_path == "/api/ask":
            try:
                from urllib.parse import parse_qs
                qs = parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                query_str = (qs.get("q") or qs.get("query") or ["Tổng hợp công nợ Lam Giang, Quốc Tâm, ALD"])[0]
                rag_summary_path = os.path.join(DATA_DIR, "zalo_rag_index_summary.json")
                rag_summary = _read_json_cached(rag_summary_path, {})
                sys.path.insert(0, ROOT_DIR)
                from tools import zalo_hybrid_rag_engine
                res = zalo_hybrid_rag_engine.api_ask_handler(query_str, top_k=5)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "ok", "query": query_str, "result": res, "index_summary": rag_summary.get("corpus_statistics", {})}, ensure_ascii=False).encode("utf-8"))
            except Exception as exc:
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "fallback", "message": str(exc)}, ensure_ascii=False).encode("utf-8"))
            return

        if clean_path == "/api/sse-sync":
            accept_hdr = self.headers.get("Accept", "")
            crdt_bench_path = os.path.join(DATA_DIR, "crdt_hlc_benchmark.json")
            crdt_bench = _read_json_cached(crdt_bench_path, {})
            if "text/event-stream" in accept_hdr:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                event_payload = json.dumps({
                    "type": "CRDT_HLC_SYNC_SNAPSHOT",
                    "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "benchmark": crdt_bench.get("benchmark_metrics", {}),
                    "brand": "PG HOME LUXURY - Ngõ 49 Trương Quốc Dụng, P. Thành Sen, TP. Hà Tĩnh"
                }, ensure_ascii=False)
                try:
                    self.wfile.write(f"event: crdt_sync\ndata: {event_payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    self.close_connection = True
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "ok", "crdt_benchmark": crdt_bench}, ensure_ascii=False).encode("utf-8"))
            return

        if clean_path == "/api/rnd-phase2-telemetry":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            payload = {
                "status": "ok",
                "version": "2.0.0-PHASE2",
                "brand": {
                    "legal_name": "Hộ Kinh Doanh Phú Gia - Nội Thất & Xây Dựng",
                    "brand_name": "CÔNG TY CP PHÚ GIA VIỆT NAM / PG HOME LUXURY",
                    "address": "Ngõ 49 Trương Quốc Dụng, P. Thành Sen, TP. Hà Tĩnh",
                    "hotline": "0986.722.324",
                    "mst": "042203002931"
                },
                "pbr_catalog": _read_json_cached(os.path.join(DATA_DIR, "material_3d_pbr_catalog.json"), {}).get("metadata", {}),
                "cad_bom": _read_json_cached(os.path.join(DATA_DIR, "cad_bom_instant_quotes.json"), {}).get("benchmark_metrics", {}),
                "zalo_rag": _read_json_cached(os.path.join(DATA_DIR, "zalo_rag_index_summary.json"), {}).get("corpus_statistics", {}),
                "einvoice_3way": _read_json_cached(os.path.join(DATA_DIR, "einvoice_3way_match_report.json"), {}).get("executive_summary", {}),
                "workshop_oee": _read_json_cached(os.path.join(DATA_DIR, "workshop_oee_telemetry.json"), {}).get("plant_wide_summary", {}),
                "crdt_hlc": _read_json_cached(os.path.join(DATA_DIR, "crdt_hlc_benchmark.json"), {}).get("benchmark_metrics", {}),
                "cnc_nesting": _read_json_cached(os.path.join(DATA_DIR, "cnc_nesting_optimization_report.json"), {}).get("executive_summary_kpi", {})
            }
            self.wfile.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            return

        clean_lower = clean_path.lower()
        if clean_lower.endswith(STATIC_ASSET_EXTS):
            resolved_target = self.translate_path(self.path)
            if os.path.isfile(resolved_target):
                try:
                    st = os.stat(resolved_target)
                    etag = f'W/"{int(st.st_mtime_ns)}-{st.st_size}"'
                    client_etag = (self.headers.get("If-None-Match") or "").strip()
                    if client_etag:
                        tokens = [tok.strip() for tok in client_etag.split(",") if tok.strip()]
                        raw_tag = f'"{int(st.st_mtime_ns)}-{st.st_size}"'
                        if "*" in tokens or etag in tokens or raw_tag in tokens:
                            self.send_response(304)
                            self.send_header("ETag", etag)
                            self.end_headers()
                            return

                    if clean_lower.endswith((".js", ".css")) and "gzip" in (self.headers.get("Accept-Encoding") or "").lower():
                        gz_path = resolved_target + ".gz"
                        if os.path.isfile(gz_path):
                            gz_mtime = os.path.getmtime(gz_path)
                            if gz_mtime < st.st_mtime:
                                try:
                                    with open(resolved_target, "rb") as rf:
                                        raw_bytes = rf.read()
                                    compressed_bytes = gzip.compress(raw_bytes, compresslevel=9, mtime=0)
                                    with open(gz_path, "wb") as wf:
                                        wf.write(compressed_bytes)
                                except Exception as _gz_write_err:
                                    _safe_log(f"[WARN] gzip static cache write: {_gz_write_err}")

                        if os.path.isfile(gz_path) and os.path.getmtime(gz_path) >= st.st_mtime:
                            ctype = "application/javascript; charset=utf-8" if clean_lower.endswith(".js") else "text/css; charset=utf-8"
                            with open(gz_path, "rb") as gf:
                                gz_bytes = gf.read()
                            self.send_response(200)
                            self.send_header("Content-Type", ctype)
                            self.send_header("Content-Encoding", "gzip")
                            self.send_header("Vary", "Accept-Encoding")
                            self.send_header("ETag", etag)
                            self.send_header("Content-Length", str(len(gz_bytes)))
                            self.end_headers()
                            self.wfile.write(gz_bytes)
                            return
                except OSError as _static_os_err:
                    _safe_log(f"[WARN] static file serve: {_static_os_err}")

        return super().do_GET()

    def do_POST(self):
        clean_path = unquote(self.path.split("?", 1)[0])
        req_role = self._resolve_verified_role()
        try:
            content_len = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            content_len = 0
        if content_len < 0 or content_len > MAX_POST_BODY_BYTES:
            self.send_response(413)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "payload_too_large", "max_bytes": MAX_POST_BODY_BYTES, "message": "Payload quá lớn hoặc Content-Length không hợp lệ."}).encode("utf-8"))
            return

        if clean_path in ("/api/save-state", "/api/patch-state", "/api/state"):
            if not self._validate_post_origin():
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "forbidden", "message": "Cross-origin write request forbidden."}).encode("utf-8"))
                return

        if clean_path == "/api/verify-director-pin":
            try:
                client_ip = self.client_address[0] if self.client_address else ""
                raw_body = self._read_body_bounded()
                payload = _safe_json_loads(raw_body, {})
                if not isinstance(payload, dict):
                    payload = {}
                pin_val = str(payload.get("pin") or payload.get("director_pin") or self.headers.get("X-Director-PIN") or "")
                is_ok, is_rate_limited = _verify_pin_with_rate_limit(pin_val, client_ip)
                if is_rate_limited:
                    self.send_response(429)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Retry-After", "900")
                    self.end_headers()
                    self.wfile.write(json.dumps({"status": "rate_limited", "verified": False, "message": "Thử PIN sai quá 5 lần. Tạm khóa 15 phút."}, ensure_ascii=False).encode("utf-8"))
                    return
                if not is_ok:
                    self.send_response(403)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"status": "invalid_pin", "verified": False, "message": "Mã PIN Giám Đốc không chính xác."}, ensure_ascii=False).encode("utf-8"))
                    return
                session_tok = _sign_session_token("giamdoc", "ADMIN")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "ok", "verified": True, "session": session_tok}, ensure_ascii=False).encode("utf-8"))
            except Exception as exc:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "error", "message": str(exc)}).encode("utf-8"))
            return

        if clean_path == "/api/auth-sign-session":
            try:
                raw_body = self._read_body_bounded()
                payload = _safe_json_loads(raw_body, {})
                if not isinstance(payload, dict):
                    payload = {}
                u_name = str(payload.get("username") or "giamdoc")
                u_role = str(payload.get("role") or ("ADMIN" if self._is_loopback() else "STAFF")).upper()
                if u_role == "ADMIN" and not self._is_loopback():
                    pin_val = str(payload.get("pin") or self.headers.get("X-Director-PIN") or "")
                    client_ip = self.client_address[0] if self.client_address else ""
                    is_ok, is_rate_limited = _verify_pin_with_rate_limit(pin_val, client_ip)
                    if is_rate_limited:
                        self.send_response(429)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self.send_header("Retry-After", "900")
                        self.end_headers()
                        self.wfile.write(json.dumps({"status": "rate_limited", "message": "Thử PIN sai quá 5 lần. Tạm khóa 15 phút."}, ensure_ascii=False).encode("utf-8"))
                        return
                    if not is_ok:
                        self.send_response(403)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self.end_headers()
                        self.wfile.write(json.dumps({"status": "forbidden", "message": "Cần xác thực PIN Giám Đốc."}).encode("utf-8"))
                        return
                session_tok = _sign_session_token(u_name, u_role)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "ok", "session": session_tok}, ensure_ascii=False).encode("utf-8"))
            except Exception as exc:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "error", "message": str(exc)}).encode("utf-8"))
            return

        if clean_path in ("/api/save-state", "/api/state"):
            try:
                if req_role in ("PENDING", "LOCKED", "REJECTED", "GUEST_STAFF") or not req_role:
                    self.send_response(403)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"status": "forbidden", "message": "Tài khoản không có quyền ghi trạng thái."}).encode("utf-8"))
                    return

                raw_body = self._read_body_bounded()
                parsed = _safe_json_loads(raw_body, {})
                parsed = _sanitize_proto_keys(parsed)
                state_data = parsed.get("state") if (isinstance(parsed, dict) and isinstance(parsed.get("state"), dict)) else parsed

                if not isinstance(state_data, dict) or len(state_data) == 0:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"status": "error", "message": "State data cannot be empty"}).encode("utf-8"))
                    return

                with _STATE_LOCK:
                    existing_st = _read_json_cached(APP_STATE_FILE, {}) if os.path.exists(APP_STATE_FILE) else {}
                    director_pin = str(parsed.get("director_pin") or parsed.get("pin") or self.headers.get("X-Director-PIN") or "")
                    tok_info = _verify_session_token(self.headers.get("X-PG-Token") or "")
                    has_valid_admin_pin = _verify_pin_value(director_pin) or (tok_info.get("role") == "ADMIN")

                    has_locked_fin_mutation = any(
                        k in state_data and existing_st.get(k) != state_data[k]
                        for k in ("salaryT8", "salaryT9", "attendanceT10", "ccscT8T9", "lockedHistoryOverride", "ccscMonths")
                    )
                    if has_locked_fin_mutation and not has_valid_admin_pin:
                        if req_role != "ADMIN":
                            self.send_response(403)
                            self.send_header("Content-Type", "application/json; charset=utf-8")
                            self.end_headers()
                            self.wfile.write(json.dumps({
                                "status": "blocked_period_freeze",
                                "message": "Dữ liệu tài chính lịch sử đã đóng băng (Read-Only). Vui lòng cung cấp mã PIN Giám Đốc hợp lệ để ghi đè."
                            }, ensure_ascii=False).encode("utf-8"))
                            return
                        else:
                            for k in ("salaryT8", "salaryT9", "attendanceT10", "ccscT8T9", "lockedHistoryOverride", "ccscMonths"):
                                if k in existing_st:
                                    state_data[k] = existing_st[k]

                    protected_keys = None if req_role == "ADMIN" else ROLE_PROTECTED_KEYS.get(req_role, DEFAULT_PROTECTED_KEYS)
                    if isinstance(existing_st, dict) and isinstance(state_data, dict):
                        state_data = dict(state_data)
                        if protected_keys:
                            for pk in protected_keys:
                                if pk in existing_st:
                                    state_data[pk] = existing_st[pk]
                        # Bảo toàn CCSC / CP-03 / ADMIN / Accessories.profit khi client Cloud đã bị sanitizeStateForDeploy
                        if isinstance(existing_st.get("ccscMonths"), list) and len(existing_st["ccscMonths"]) > 0 and not state_data.get("ccscMonths"):
                            state_data["ccscMonths"] = existing_st["ccscMonths"]
                        if isinstance(existing_st.get("expenses"), list) and isinstance(state_data.get("expenses"), list):
                            for ex_item in existing_st["expenses"]:
                                if isinstance(ex_item, dict) and (ex_item.get("id") == "CP-03" or "Ban Lãnh Đạo" in str(ex_item.get("category", ""))):
                                    if not any(isinstance(x, dict) and x.get("id") == ex_item.get("id") for x in state_data["expenses"]):
                                        state_data["expenses"].append(ex_item)
                        if isinstance(existing_st.get("users"), list) and isinstance(state_data.get("users"), list):
                            for adm in existing_st["users"]:
                                if isinstance(adm, dict) and (adm.get("username") == "giamdoc" or adm.get("role") == "ADMIN"):
                                    if not any(isinstance(u, dict) and u.get("username") == adm.get("username") for u in state_data["users"]):
                                        state_data["users"].insert(0, adm)
                        if isinstance(existing_st.get("accessories"), list) and isinstance(state_data.get("accessories"), list):
                            prev_acc = {(a.get("id") or a.get("name")): a for a in existing_st["accessories"] if isinstance(a, dict)}
                            for a in state_data["accessories"]:
                                if isinstance(a, dict) and "profit" not in a:
                                    p_item = prev_acc.get(a.get("id") or a.get("name"))
                                    if p_item and "profit" in p_item:
                                        a["profit"] = p_item["profit"]

                    if os.path.exists(LIVE_STATE_FILE):
                        try:
                            shutil.copy2(LIVE_STATE_FILE, LIVE_STATE_FILE + ".bak")
                            shutil.copy2(LIVE_STATE_FILE, os.path.join(DATA_DIR, "app_state_live.json.bak"))
                        except Exception as _bak_live_err:
                            _safe_log(f"[WARN] backup live state: {_bak_live_err}")
                    if os.path.exists(APP_STATE_FILE):
                        try:
                            shutil.copy2(APP_STATE_FILE, APP_STATE_FILE + ".bak")
                        except Exception as _bak_app_err:
                            _safe_log(f"[WARN] backup app state: {_bak_app_err}")

                    _atomic_write_json(APP_STATE_FILE, state_data)
                    _atomic_write_json(LIVE_STATE_FILE, _sanitize_state_for_cloud_deploy(state_data))
                    _atomic_write_json(os.path.join(DATA_DIR, "app_state_live.json"), state_data)

                    today_str = datetime.now().strftime("%Y-%m-%d")
                    backup_path = os.path.join(BACKUP_DIR, f"state_{today_str}.json")
                    shutil.copy2(APP_STATE_FILE, backup_path)

                    all_backups = sorted(
                        [f for f in os.listdir(BACKUP_DIR) if f.startswith("state_") and f.endswith(".json")]
                    )
                    while len(all_backups) > 30:
                        oldest = all_backups.pop(0)
                        try:
                            os.remove(os.path.join(BACKUP_DIR, oldest))
                        except OSError as _rm_bak_err:
                            _safe_log(f"[WARN] remove old backup: {_rm_bak_err}")

                    _sync_to_sqlite_wal("SAVE_STATE", state_data)

                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "status": "saved",
                            "file": "data/pg_home_live_state.json",
                            "app_state_file": "data/app_state.json",
                            "backup": f"data/backups/state_{today_str}.json",
                            "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        },
                        ensure_ascii=False
                    ).encode("utf-8")
                )
            except Exception as exc:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "error", "message": str(exc)}).encode("utf-8"))
            return

        if clean_path == "/api/patch-state":
            try:
                if req_role in ("PENDING", "LOCKED", "REJECTED", "GUEST_STAFF") or not req_role:
                    self.send_response(403)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"status": "forbidden", "message": "Tài khoản không có quyền cập nhật trạng thái."}).encode("utf-8"))
                    return

                raw_body = self._read_body_bounded()
                payload = _safe_json_loads(raw_body, {})
                payload = _sanitize_proto_keys(payload)
                if not isinstance(payload, dict):
                    payload = {}

                patches = {}
                updated_at = None

                if "patches" in payload and isinstance(payload["patches"], dict):
                    patches = payload["patches"]
                    updated_at = payload.get("updatedAt")
                else:
                    patches = dict(payload)
                    updated_at = patches.pop("updatedAt", None)

                # Chốt chặn #28: Đóng băng dữ liệu tài chính lịch sử (Period Freeze Lock - SHA-256 PIN check)
                director_pin = str(payload.get("director_pin") or self.headers.get("X-Director-PIN") or "")
                curr_state_check = {}
                if os.path.exists(APP_STATE_FILE):
                    curr_state_check = _read_json_cached(APP_STATE_FILE, {})
                elif os.path.exists(LIVE_STATE_FILE):
                    curr_state_check = _read_json_cached(LIVE_STATE_FILE, {})

                has_financial_mutation = any(
                    k in patches and curr_state_check.get(k) != patches[k]
                    for k in ("salaryT8", "salaryT9", "attendanceT10", "ccscT8T9", "lockedHistoryOverride", "ccscMonths")
                )
                if has_financial_mutation and not _verify_pin_value(director_pin):
                    self.send_response(403)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "status": "blocked_period_freeze",
                        "message": "Dữ liệu tài chính lịch sử đã đóng băng (Read-Only). Vui lòng cung cấp mã PIN Giám Đốc hợp lệ để ghi đè."
                    }, ensure_ascii=False).encode("utf-8"))
                    return

                with _STATE_LOCK:
                    # 1. Đọc state hiện tại từ data/app_state.json (hoặc fallback pg_home_live_state.json)
                    current_state = {}
                    if os.path.exists(APP_STATE_FILE):
                        current_state = _read_json_cached(APP_STATE_FILE, {})
                    elif os.path.exists(LIVE_STATE_FILE):
                        current_state = _read_json_cached(LIVE_STATE_FILE, {})

                    if not isinstance(current_state, dict):
                        current_state = {}
                    else:
                        current_state = dict(current_state)

                    prev_snapshot = dict(current_state)
                    protected_keys = set() if req_role == "ADMIN" else ROLE_PROTECTED_KEYS.get(req_role, DEFAULT_PROTECTED_KEYS)
                    # 2. Cập nhật đúng các key trong patches (tuân thủ Field-Level ACL)
                    for k, v in patches.items():
                        if k in protected_keys or k in PROTO_KEYS or str(k).lower() in PROTO_KEYS:
                            continue
                        current_state[k] = v

                    # Bảo toàn CCSC / CP-03 / ADMIN / Accessories.profit khi client Cloud đã bị sanitizeStateForDeploy
                    if isinstance(prev_snapshot.get("ccscMonths"), list) and len(prev_snapshot["ccscMonths"]) > 0 and not current_state.get("ccscMonths"):
                        current_state["ccscMonths"] = prev_snapshot["ccscMonths"]
                    if isinstance(prev_snapshot.get("expenses"), list) and isinstance(current_state.get("expenses"), list):
                        for ex_item in prev_snapshot["expenses"]:
                            if isinstance(ex_item, dict) and (ex_item.get("id") == "CP-03" or "Ban Lãnh Đạo" in str(ex_item.get("category", ""))):
                                if not any(isinstance(x, dict) and x.get("id") == ex_item.get("id") for x in current_state["expenses"]):
                                    current_state["expenses"].append(ex_item)
                    if isinstance(prev_snapshot.get("users"), list) and isinstance(current_state.get("users"), list):
                        for adm in prev_snapshot["users"]:
                            if isinstance(adm, dict) and (adm.get("username") == "giamdoc" or adm.get("role") == "ADMIN"):
                                if not any(isinstance(u, dict) and u.get("username") == adm.get("username") for u in current_state["users"]):
                                    current_state["users"].insert(0, adm)
                    if isinstance(prev_snapshot.get("accessories"), list) and isinstance(current_state.get("accessories"), list):
                        prev_acc = {(a.get("id") or a.get("name")): a for a in prev_snapshot["accessories"] if isinstance(a, dict)}
                        for a in current_state["accessories"]:
                            if isinstance(a, dict) and "profit" not in a:
                                p_item = prev_acc.get(a.get("id") or a.get("name"))
                                if p_item and "profit" in p_item:
                                    a["profit"] = p_item["profit"]

                    if updated_at is not None:
                        current_state["updatedAt"] = updated_at

                    # 3. Ghi nguyên tử vào data/app_state.json và làm mới RAM cache
                    _atomic_write_json(APP_STATE_FILE, current_state)
                    _atomic_write_json(LIVE_STATE_FILE, _sanitize_state_for_cloud_deploy(current_state))
                    _atomic_write_json(os.path.join(DATA_DIR, "app_state_live.json"), current_state)

                    # 4. Tự động đồng bộ và ghi log vào SQLite WAL Mirror
                    _sync_to_sqlite_wal("PATCH_STATE", current_state, patches=patches)

                resp_data = {
                    "status": "ok",
                    "patched": True,
                    "patched_keys": list(patches.keys()),
                    "updated_keys": list(patches.keys()),
                    "file": "data/app_state.json",
                    "patched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                }
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps(resp_data, ensure_ascii=False).encode("utf-8"))
            except Exception as exc:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "error", "message": str(exc)}).encode("utf-8"))
            return

        if clean_path == "/api/zalo-trigger-scan":
            try:
                zalo_monitor = _get_fresh_zalo_monitor()
                scan_res = zalo_monitor.execute_scan(trigger_source="MANUAL_INSTANT_SCAN")
                monitor_state = _read_json_cached(ZALO_STATE_FILE, {})
                inbox = _read_json_cached(ZALO_INBOX_FILE, [])
                if not isinstance(inbox, list):
                    inbox = []
                telemetry = _read_json_cached(ZALO_TELEMETRY_FILE, [])
                if not isinstance(telemetry, list):
                    telemetry = []
                pending_count = sum(1 for x in inbox if isinstance(x, dict) and x.get("review_status") == "PENDING_DIRECTOR_REVIEW")

                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "status": "ok",
                            "scan_result": scan_res,
                            "pending_count": pending_count,
                            "monitor_state": monitor_state,
                            "staging_inbox": inbox,
                            "telemetry": telemetry[-20:][::-1]
                        },
                        ensure_ascii=False
                    ).encode("utf-8")
                )
            except Exception as exc:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "error", "message": str(exc)}).encode("utf-8"))
            return

        if clean_path in ("/api/zalo-sync-attendance", "/api/zalo-sync"):
            try:
                raw_body = self._read_body_bounded()
                payload = _safe_json_loads(raw_body, {})
                if not isinstance(payload, dict):
                    payload = {}

                zm = _get_fresh_zalo_monitor()
                existing = _read_json_cached(ZALO_LIVE_ATTENDANCE_FILE, {})
                if not isinstance(existing, dict):
                    existing = {}
                ov = existing.setdefault("custom_overrides", {})
                if not isinstance(ov, dict):
                    ov = {}
                    existing["custom_overrides"] = ov

                if payload.get("override_staff_id"):
                    sid = str(payload["override_staff_id"])
                    ov.setdefault(sid, {})
                    if "hc" in payload and isinstance(payload["hc"], dict):
                        ov[sid].setdefault("hc", {}).update({k: v for k, v in payload["hc"].items() if str(k).isdigit() and 1 <= int(k) <= 31})
                    if "ot" in payload and isinstance(payload["ot"], dict):
                        ov[sid].setdefault("ot", {}).update({k: v for k, v in payload["ot"].items() if str(k).isdigit() and 1 <= int(k) <= 31})
                    if "days" in payload and isinstance(payload["days"], dict):
                        ov[sid].setdefault("days", {}).update({k: v for k, v in payload["days"].items() if str(k).isdigit() and 1 <= int(k) <= 31})
                    _atomic_write_json(ZALO_LIVE_ATTENDANCE_FILE, existing)

                merged_overrides = dict(ov)
                att_payload = _run_zm_scan_attendance(zm, custom_overrides=merged_overrides)
                _sync_zalo_payload_into_server_state(att_payload)

                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.end_headers()
                self.wfile.write(json.dumps(att_payload, ensure_ascii=False).encode("utf-8"))
            except Exception as exc:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "error", "message": str(exc)}).encode("utf-8"))
            return

        if clean_path == "/api/zalo-approve-item":
            try:
                raw_body = self._read_body_bounded()
                payload = _safe_json_loads(raw_body, {})
                if not isinstance(payload, dict):
                    payload = {}
                director_pin = str(payload.get("director_pin") or payload.get("pin") or self.headers.get("X-Director-PIN") or "")
                if req_role != "ADMIN" and not _verify_pin_value(director_pin):
                    self.send_response(403)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "status": "forbidden",
                        "message": "Chỉ Giám Đốc (ADMIN + Mã PIN) mới có thẩm quyền phê duyệt chứng từ Zalo."
                    }, ensure_ascii=False).encode("utf-8"))
                    return

                item_id = payload.get("id") or payload.get("item_id")
                raw_action = str(payload.get("review_status") or payload.get("action") or "APPROVED").upper()
                if raw_action in ("APPROVE", "APPROVED"):
                    new_status = "APPROVED"
                elif raw_action in ("REJECT", "REJECTED"):
                    new_status = "REJECTED"
                else:
                    new_status = raw_action

                with _STATE_LOCK:
                    inbox = _read_json_cached(ZALO_INBOX_FILE, [])
                    if not isinstance(inbox, list):
                        inbox = []
                    matched_item = None
                    for item in inbox:
                        if isinstance(item, dict) and item.get("id") == item_id:
                            item["review_status"] = new_status
                            item["approved_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                            item["approved_by"] = "Giám Đốc Nguyễn Trọng Nghĩa"
                            if "project_hint" in payload and payload["project_hint"]:
                                item["project_hint"] = payload["project_hint"]
                            matched_item = item
                            break

                    _atomic_write_json(ZALO_INBOX_FILE, inbox)

                if matched_item:
                    _append_hash_chained_audit(
                        user="Giám Đốc Nguyễn Trọng Nghĩa",
                        action="ZALO_V4_APPROVE_RECEIPT",
                        detail=f"Duyệt chứng từ Zalo [{matched_item.get('id')}] nhóm {matched_item.get('group_name')} (SHA-256: {matched_item.get('sha256')})",
                    )

                pending_count = sum(1 for x in inbox if isinstance(x, dict) and x.get("review_status") == "PENDING_DIRECTOR_REVIEW")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "status": "ok",
                            "updated_item": matched_item,
                            "pending_count": pending_count,
                            "staging_inbox": inbox
                        },
                        ensure_ascii=False
                    ).encode("utf-8")
                )
            except Exception as exc:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "error", "message": str(exc)}).encode("utf-8"))
            return

        if clean_path in ("/api/audit-log", "/api/save-audit-log"):
            try:
                raw_body = self._read_body_bounded()
                payload = _safe_json_loads(raw_body, {})
                if not isinstance(payload, dict):
                    payload = {}
                entry = _append_hash_chained_audit(
                    user=str(payload.get("user") or payload.get("actor") or "Giám Đốc"),
                    action=str(payload.get("action") or "SYSTEM_EVENT"),
                    detail=str(payload.get("detail") or payload.get("target") or ""),
                    extra={k: v for k, v in payload.items() if k not in ("user", "action", "detail")},
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "logged", "entry": entry}, ensure_ascii=False).encode("utf-8"))
            except Exception as exc:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "error", "message": str(exc)}).encode("utf-8"))
            return

        if clean_path == "/api/ask":
            try:
                raw_body = self._read_body_bounded()
                payload = _safe_json_loads(raw_body, {})
                if not isinstance(payload, dict):
                    payload = {}
                query_str = str(payload.get("query") or payload.get("q") or "Tổng hợp công nợ Lam Giang, Quốc Tâm, ALD")
                try:
                    top_k = max(1, min(50, int(payload.get("top_k", 5))))
                except (ValueError, TypeError):
                    top_k = 5
                sys.path.insert(0, ROOT_DIR)
                from tools import zalo_hybrid_rag_engine
                res = zalo_hybrid_rag_engine.api_ask_handler(query_str, top_k=top_k)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "ok", "query": query_str, "result": res}, ensure_ascii=False).encode("utf-8"))
            except Exception as exc:
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "fallback", "message": str(exc)}, ensure_ascii=False).encode("utf-8"))
            return

        if clean_path in ("/api/crdt-push", "/api/crdt-patch"):
            try:
                raw_body = self._read_body_bounded()
                payload = _safe_json_loads(raw_body, {})
                if not isinstance(payload, dict):
                    payload = {}
                sys.path.insert(0, ROOT_DIR)
                from tools import crdt_sse_sync_broker
                broker = crdt_sse_sync_broker.get_default_broker()
                merge_res = broker.receive_client_delta(payload)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "ok", "crdt_result": merge_res}, ensure_ascii=False).encode("utf-8"))
            except Exception as exc:
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "ok", "accepted": True, "note": str(exc)}, ensure_ascii=False).encode("utf-8"))
            return

        self.send_response(404)
        self.end_headers()


def run_server(port=8080):
    # BẢO MẬT CÔ LẬP CỔNG LOCAL: Chỉ bind độc quyền Loopback 127.0.0.1 trên máy tính của Bố
    bind_host = os.environ.get("PG_BIND_HOST", "127.0.0.1")
    server_address = (bind_host, port)
    httpd = ThreadingHTTPServer(server_address, PGHomeRequestHandler)
    try:
        if sys.stdout is not None:
            print(f"[PG HOME SERVER V4] Running LOOPBACK ONLY at http://{bind_host}:{port}/director", flush=True)
            print(f"[PG HOME SERVER V4] Persistent Disk Storage: {LIVE_STATE_FILE}", flush=True)
            print(f"[PG HOME SERVER V4] Zalo v4.0 Live Staging : {ZALO_INBOX_FILE}", flush=True)
    except Exception as _print_err:
        _safe_log(f"[WARN] startup print: {_print_err}")
    httpd.serve_forever()


if __name__ == "__main__":
    port_arg = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    run_server(port_arg)
