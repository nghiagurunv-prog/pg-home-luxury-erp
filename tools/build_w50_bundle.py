#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
==============================================================================
HỆ THỐNG QUẢN TRỊ & TỰ ĐỘNG HÓA PHÚ GIA - PG HOME LUXURY
HỘ KINH DOANH PHÚ GIA - NỘI THẤT & XÂY DỰNG
THƯƠNG HIỆU: CÔNG TY CP PHÚ GIA VIỆT NAM / PG HOME LUXURY
MST/ĐKKD: 042203002931 | HOTLINE: 0986.722.324
ĐỊA CHỈ: Ngõ 49 Trương Quốc Dụng, P. Thành Sen, TP. Hà Tĩnh
==============================================================================
TOOL: build_w50_bundle.py
CÔNG DỤNG:
  - Đóng gói 2 gói Bundle vật lý tách biệt 100%:
    1. F:\\PG Home - Quản trị\\web_app\\modules\\pg_w50_master.bundle.js (+ .gz)
       (49 module an toàn cho Cloud Staff, loại trừ 100% w01..w04, w38, w45).
    2. F:\\PG Home - Quản trị\\local_admin_vault\\modules\\pg_w50_master.bundle.js (+ .gz)
       (55 module đầy đủ cho Local Director Vault với khóa bảo vệ Loopback).
  - Đóng gói CSS Bundle (W41, W42) cho cả 2 phân hệ.
  - Tự động đồng bộ web_app/app.js.gz.
  - Tạo header comment phân tách rõ ràng từng module và bảng SHA-256 manifest.
  - Tự động chạy 'node --check' với cờ Stealth CREATE_NO_WINDOW = 0x08000000.
  - Tuân thủ nghiêm ngặt Hiến Pháp Kỷ Luật Thép (Zero-Trust Audit, Brand Identity, Stealth).
==============================================================================
"""

import os
import sys
import re
import gzip
import shutil
import hashlib
import datetime
import subprocess

# Danh sách tiền tố module tuyệt mật của Ban Giám Đốc (CCSC)
ADMIN_ONLY_PREFIXES = ("w01_", "w02_", "w03_", "w04_", "w38_", "w45_")

# Đường dẫn mặc định chuẩn hóa
BASE_DIR = r"F:\PG Home - Quản trị"
DEFAULT_MODULES_DIR = os.path.join(BASE_DIR, "web_app", "modules")
VAULT_MODULES_DIR = os.path.join(BASE_DIR, "local_admin_vault", "modules")


def compute_sha256_bytes(data: bytes) -> str:
    """Tính SHA-256 hash của một chuỗi bytes."""
    hasher = hashlib.sha256()
    hasher.update(data)
    return hasher.hexdigest()


def compute_sha256_file(filepath: str) -> str:
    """Tính SHA-256 hash của một file trên đĩa."""
    hasher = hashlib.sha256()
    with open(filepath, "rb") as f:
        while chunk := f.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


def extract_w_number(filename: str) -> int:
    """Trích xuất số thứ tự từ tên file wXX_*.js/css. Đảm bảo w50 luôn xếp cuối cùng."""
    m = re.match(r"^w(\d+)", filename, re.IGNORECASE)
    if not m:
        return 9999
    num = int(m.group(1))
    return 9998 if num == 50 else num


def scan_and_order_files(modules_dir: str, is_vault: bool = False):
    """
    Quét danh sách các file wXX trong thư mục modules và phân loại:
      - File JS: w01–w40, w43–w49, w51–w57, và w50 ở cuối cùng.
      - 2 file CSS: w41, w42, sắp xếp theo thứ tự số.
    """
    if not os.path.isdir(modules_dir):
        raise FileNotFoundError(f"Không tìm thấy thư mục modules: {modules_dir}")

    all_entries = os.listdir(modules_dir)

    js_files = []
    css_files = []

    for entry in all_entries:
        if not entry.lower().startswith("w"):
            continue
        full_path = os.path.join(modules_dir, entry)
        if not os.path.isfile(full_path):
            continue

        if entry.lower().endswith(".js"):
            # Nếu là bản Web App Cloud (không phải vault), tuyệt đối cấm đưa module bảo mật vào
            if not is_vault and entry.lower().startswith(ADMIN_ONLY_PREFIXES):
                continue
            js_files.append(entry)
        elif entry.lower().endswith(".css"):
            css_files.append(entry)

    # Sắp xếp số thứ tự (w50 được đẩy xuống cuối cùng)
    js_files.sort(key=extract_w_number)
    css_files.sort(key=extract_w_number)

    # Kiểm tra số lượng
    min_js_expected = 50 if is_vault else 45
    if len(js_files) < min_js_expected:
        raise ValueError(
            f"Số lượng file JS thiếu (tìm thấy {len(js_files)} file trong {modules_dir})"
        )
    if len(css_files) != 2:
        raise ValueError(
            f"Số lượng file CSS không đúng 2 file (tìm thấy {len(css_files)} file: {css_files})"
        )

    # Đảm bảo w50_master_hub_loader.js nằm cuối cùng
    last_js = js_files[-1]
    if not last_js.startswith("w50_"):
        raise ValueError(
            f"File JS cuối cùng phải là w50_master_hub_loader.js, nhưng hiện tại là: {last_js}"
        )

    return js_files, css_files


def build_js_bundle(modules_dir: str, js_files: list, output_path: str, is_vault: bool = False) -> dict:
    """
    Đóng gói các file JS thành pg_w50_master.bundle.js có header comment và SHA-256 build manifest.
    """
    manifest_entries = []
    total_source_bytes = 0

    file_contents = []
    for idx, fname in enumerate(js_files, start=1):
        fpath = os.path.join(modules_dir, fname)
        with open(fpath, "rb") as f:
            raw_bytes = f.read()

        file_sha256 = compute_sha256_bytes(raw_bytes)
        file_size = len(raw_bytes)
        total_source_bytes += file_size

        text_content = raw_bytes.decode("utf-8-sig")

        manifest_entries.append({
            "index": idx,
            "filename": fname,
            "size": file_size,
            "sha256": file_sha256,
        })
        file_contents.append((fname, file_size, file_sha256, text_content))

    now_iso = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    edition_label = "LOCAL DIRECTOR EDITION (FULL 55 MODULES - LOOPBACK SECURED)" if is_vault else "CLOUD STAFF DEPLOY (49 MODULES - ZERO CCSC SECRETS)"

    header_lines = [
        "/**",
        " * ============================================================================",
        " * PG HOME LUXURY - ENTERPRISE OPTIMIZATION ARCHITECTURE",
        " * HỘ KINH DOANH PHÚ GIA - NỘI THẤT & XÂY DỰNG",
        " * THƯƠNG HIỆU: CÔNG TY CP PHÚ GIA VIỆT NAM / PG HOME LUXURY",
        " * MST/ĐKKD: 042203002931 | HOTLINE: 0986.722.324",
        " * ĐỊA CHỈ: Ngõ 49 Trương Quốc Dụng, P. Thành Sen, TP. Hà Tĩnh",
        " * ============================================================================",
        f" * MASTER JAVASCRIPT BUNDLE: pg_w50_master.bundle.js",
        f" * EDITION: {edition_label}",
        f" * BUILD TIMESTAMP: {now_iso}",
        f" * TOTAL MODULES: {len(js_files)} JS Modules",
        f" * TOTAL SOURCE BYTES: {total_source_bytes:,} bytes",
        " * TARGET: Production Web Application Hub & Offline Runtime",
        " * ============================================================================",
        " * BUILD MANIFEST (SHA-256 INTEGRITY MATRIX):",
    ]

    for item in manifest_entries:
        line = f" * [{item['index']:02d}] {item['filename']:<36} | {item['size']:>8,} B | SHA256: {item['sha256']}"
        header_lines.append(line)

    header_lines.extend([
        " * ============================================================================",
        " */",
        "",
        "// Global bundle namespace initialization & safety gate",
        "if (typeof window !== 'undefined') {",
    ])

    if is_vault:
        header_lines.extend([
            "    window.__PG_IS_LOCAL_DIRECTOR_PC__ = (window.location.protocol === 'file:' || window.location.hostname === '127.0.0.1' || window.location.hostname === 'localhost') && !window.location.pathname.includes('/deploy') && !window.location.search.includes('edition=deploy');",
            "    window.__PG_W50_BUNDLE_INFO__ = Object.freeze({",
            "        name: 'pg_w50_master.bundle.js',",
            "        edition: 'LOCAL_DIRECTOR_VAULT',",
            f"        buildDate: '{now_iso}',",
            f"        moduleCount: {len(js_files)},",
            f"        totalSourceBytes: {total_source_bytes},",
            "        brand: 'HỘ KINH DOANH PHÚ GIA - NỘI THẤT & XÂY DỰNG',",
            "        mst: '042203002931',",
            "        hotline: '0986.722.324',",
            "        address: 'Ngõ 49 Trương Quốc Dụng, P. Thành Sen, TP. Hà Tĩnh'",
            "    });",
            "}",
            "",
        ])
    else:
        header_lines.extend([
            "    window.__PG_IS_LOCAL_DIRECTOR_PC__ = false;",
            "    window.__PG_W50_BUNDLE_INFO__ = Object.freeze({",
            "        name: 'pg_w50_master.bundle.js',",
            "        edition: 'CLOUD_STAFF_DEPLOY',",
            f"        buildDate: '{now_iso}',",
            f"        moduleCount: {len(js_files)},",
            f"        totalSourceBytes: {total_source_bytes},",
            "        brand: 'HỘ KINH DOANH PHÚ GIA - NỘI THẤT & XÂY DỰNG',",
            "        mst: '042203002931',",
            "        hotline: '0986.722.324',",
            "        address: 'Ngõ 49 Trương Quốc Dụng, P. Thành Sen, TP. Hà Tĩnh'",
            "    });",
            "}",
            "",
        ])

    bundle_parts = ["\n".join(header_lines)]

    for idx, (fname, fsize, fsha, text) in enumerate(file_contents, start=1):
        separator = [
            "",
            "// ============================================================================",
            f"// [MODULE {idx:02d}/{len(js_files):02d}] {fname}",
            f"// SOURCE SIZE: {fsize:,} bytes | SHA-256: {fsha}",
            "// ============================================================================",
            "",
        ]
        bundle_parts.append("\n".join(separator))

        if is_vault and fname.startswith(ADMIN_ONLY_PREFIXES):
            bundle_parts.append(f"\n/* === MODULE: {fname} (LOCAL DIRECTOR PC ONLY) === */\n")
            bundle_parts.append(f"if (window.__PG_IS_LOCAL_DIRECTOR_PC__) {{\n{text}\n}}\n")
        else:
            bundle_parts.append(text)

        if not text.rstrip().endswith(";"):
            bundle_parts.append("\n;\n")
        else:
            bundle_parts.append("\n")

    full_bundle_text = "".join(bundle_parts)

    with open(output_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(full_bundle_text)

    # Pre-compress deterministic static gzip bundle (.gz)
    gz_path = output_path + ".gz"
    with open(gz_path, "wb") as gz_f:
        with gzip.GzipFile(filename="", mode="wb", fileobj=gz_f, compresslevel=9, mtime=0) as gz:
            gz.write(full_bundle_text.encode("utf-8"))

    bundle_size = os.path.getsize(output_path)
    bundle_sha256 = compute_sha256_file(output_path)

    return {
        "output_path": output_path,
        "bundle_size": bundle_size,
        "bundle_sha256": bundle_sha256,
        "total_source_bytes": total_source_bytes,
        "module_count": len(js_files),
        "manifest": manifest_entries,
    }


def build_css_bundle(modules_dir: str, css_files: list, output_path: str) -> dict:
    """
    Đóng gói 2 file CSS thành pg_w50_master.bundle.css có header comment và SHA-256 build manifest.
    """
    manifest_entries = []
    total_source_bytes = 0

    file_contents = []
    for idx, fname in enumerate(css_files, start=1):
        fpath = os.path.join(modules_dir, fname)
        with open(fpath, "rb") as f:
            raw_bytes = f.read()

        file_sha256 = compute_sha256_bytes(raw_bytes)
        file_size = len(raw_bytes)
        total_source_bytes += file_size

        text_content = raw_bytes.decode("utf-8-sig")

        manifest_entries.append({
            "index": idx,
            "filename": fname,
            "size": file_size,
            "sha256": file_sha256,
        })
        file_contents.append((fname, file_size, file_sha256, text_content))

    now_iso = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    header_lines = [
        "/**",
        " * ============================================================================",
        " * PG HOME LUXURY - ENTERPRISE OPTIMIZATION ARCHITECTURE",
        " * HỘ KINH DOANH PHÚ GIA - NỘI THẤT & XÂY DỰNG",
        " * THƯƠNG HIỆU: CÔNG TY CP PHÚ GIA VIỆT NAM / PG HOME LUXURY",
        " * MST/ĐKKD: 042203002931 | HOTLINE: 0986.722.324",
        " * ĐỊA CHỈ: Ngõ 49 Trương Quốc Dụng, P. Thành Sen, TP. Hà Tĩnh",
        " * ============================================================================",
        " * MASTER STYLESHEET BUNDLE: pg_w50_master.bundle.css",
        f" * BUILD TIMESTAMP: {now_iso}",
        f" * TOTAL MODULES: {len(css_files)} CSS Modules (W41, W42)",
        f" * TOTAL SOURCE BYTES: {total_source_bytes:,} bytes",
        " * ============================================================================",
        " * BUILD MANIFEST (SHA-256 INTEGRITY MATRIX):",
    ]

    for item in manifest_entries:
        line = f" * [{item['index']:02d}] {item['filename']:<36} | {item['size']:>8,} B | SHA256: {item['sha256']}"
        header_lines.append(line)

    header_lines.extend([
        " * ============================================================================",
        " */",
        "",
    ])

    bundle_parts = ["\n".join(header_lines)]

    for idx, (fname, fsize, fsha, text) in enumerate(file_contents, start=1):
        separator = [
            "",
            "/* ============================================================================ */",
            f"/* [MODULE {idx:02d}/{len(css_files):02d}] {fname} */",
            f"/* SOURCE SIZE: {fsize:,} bytes | SHA-256: {fsha} */",
            "/* ============================================================================ */",
            "",
        ]
        bundle_parts.append("\n".join(separator))
        bundle_parts.append(text)
        bundle_parts.append("\n")

    full_bundle_text = "".join(bundle_parts)

    with open(output_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(full_bundle_text)

    # Pre-compress deterministic static gzip bundle (.gz)
    gz_path = output_path + ".gz"
    with open(gz_path, "wb") as gz_f:
        with gzip.GzipFile(filename="", mode="wb", fileobj=gz_f, compresslevel=9, mtime=0) as gz:
            gz.write(full_bundle_text.encode("utf-8"))

    bundle_size = os.path.getsize(output_path)
    bundle_sha256 = compute_sha256_file(output_path)

    return {
        "output_path": output_path,
        "bundle_size": bundle_size,
        "bundle_sha256": bundle_sha256,
        "total_source_bytes": total_source_bytes,
        "module_count": len(css_files),
        "manifest": manifest_entries,
    }


def run_node_check(js_bundle_path: str) -> tuple[bool, str]:
    """
    Chạy lệnh 'node --check <file>' để kiểm tra cú pháp JS.
    Trả về (is_passed, output_message).
    """
    if not shutil.which("node"):
        return True, "Node.js không được cài đặt trên máy, bỏ qua kiểm tra cú pháp."

    cmd = ["node", "--check", js_bundle_path]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=0x08000000 if os.name == "nt" else 0
        )
        if proc.returncode == 0:
            return True, "Node syntax check PASS (exit code 0, no errors)"
        else:
            err = proc.stderr.strip() or proc.stdout.strip()
            return False, f"Node syntax check FAILED (code {proc.returncode}):\n{err}"
    except Exception as ex:
        return False, f"Lỗi thực thi lệnh node: {str(ex)}"


def build_single_edition(modules_dir: str, is_vault: bool):
    """Xây dựng một phiên bản bundle (Web App Cloud hoặc Local Director Vault)."""
    js_bundle_path = os.path.join(modules_dir, "pg_w50_master.bundle.js")
    css_bundle_path = os.path.join(modules_dir, "pg_w50_master.bundle.css")

    tag = "LOCAL DIRECTOR VAULT" if is_vault else "WEB APP CLOUD STAFF"
    print("\n" + "=" * 80)
    print(f"[*] ĐANG ĐÓNG GÓI PHÂN HỆ: {tag}")
    print(f"[*] Thư mục: {modules_dir}")
    print("=" * 80)

    js_files, css_files = scan_and_order_files(modules_dir, is_vault=is_vault)
    print(f"[*] Đã xác định {len(js_files)} file JS (w50 ở cuối cùng).")
    print(f"[*] Đã xác định {len(css_files)} file CSS: {', '.join(css_files)}")

    # 1. JS Bundle
    js_result = build_js_bundle(modules_dir, js_files, js_bundle_path, is_vault=is_vault)
    print(f"[+] Hoàn thành JS Bundle ({js_result['bundle_size']:,} bytes)")

    # 2. CSS Bundle
    css_result = build_css_bundle(modules_dir, css_files, css_bundle_path)
    print(f"[+] Hoàn thành CSS Bundle ({css_result['bundle_size']:,} bytes)")

    # 3. Node Check
    passed, check_msg = run_node_check(js_bundle_path)
    if not passed:
        print(f"[FAILED] {check_msg}")
        sys.exit(1)
    print(f"[+] {check_msg}")

    return js_result, css_result


def main():
    print("=" * 80)
    print("PG HOME LUXURY - W50 MODULES BUNDLE BUILDER V31.1")
    print("HỘ KINH DOANH PHÚ GIA - NỘI THẤT & XÂY DỰNG")
    print("MST: 042203002931 | HOTLINE: 0986.722.324")
    print("XƯỞNG SẢN XUẤT: Ngõ 49 Trương Quốc Dụng, P. Thành Sen, TP. Hà Tĩnh")
    print("VĂN PHÒNG: 35 Đồng Quế, P. Thành Sen, TP. Hà Tĩnh")
    print("=" * 80)

    if len(sys.argv) > 1:
        target_dir = sys.argv[1]
        is_vault = "local_admin_vault" in target_dir.lower()
        build_single_edition(target_dir, is_vault=is_vault)
    else:
        # Mặc định đóng gói CẢ 2 phân hệ vật lý để đồng bộ tuyệt đối 100%
        # 1. Web App Cloud
        build_single_edition(DEFAULT_MODULES_DIR, is_vault=False)

        # 2. Local Vault (nếu tồn tại)
        if os.path.exists(VAULT_MODULES_DIR):
            build_single_edition(VAULT_MODULES_DIR, is_vault=True)

        # 3. Đồng bộ web_app/app.js.gz
        app_js_path = os.path.join(BASE_DIR, "web_app", "app.js")
        if os.path.isfile(app_js_path):
            try:
                with open(app_js_path, "rb") as f_in:
                    raw_app_js = f_in.read()
                gz_app_js_path = app_js_path + ".gz"
                with open(gz_app_js_path, "wb") as gz_out:
                    with gzip.GzipFile(filename="", mode="wb", fileobj=gz_out, compresslevel=9, mtime=0) as gz:
                        gz.write(raw_app_js)
                print(f"\n[+] Đã đồng bộ {gz_app_js_path} ({len(raw_app_js):,} B -> {os.path.getsize(gz_app_js_path):,} B)")
            except Exception as ex:
                print(f"[!] Cảnh báo nén app.js.gz: {ex}")

    print("\n" + "=" * 80)
    print("[SUCCESS] HOÀN TẤT ĐÓNG GÓI BUNDLE HỆ THỐNG MODULES W01..W57")
    print("=" * 80)


if __name__ == "__main__":
    main()
