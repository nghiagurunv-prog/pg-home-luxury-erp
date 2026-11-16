/**
 * ============================================================================
 * PG HOME LUXURY - ENTERPRISE SERVICE WORKER (PWA)
 * HỘ KINH DOANH PHÚ GIA - NỘI THẤT & XÂY DỰNG
 * Mã số HKD: 042203002931 | Hotline: 0986.722.324
 * Địa chỉ: Ngõ 49 Trương Quốc Dụng, P. Thành Sen, TP. Hà Tĩnh
 * ============================================================================
 * Phiên bản Cache: pg-home-erp-v2026.11.08
 * Chiến lược:
 *   1. Network-First kèm Cache Fallback: Cho /api/load-state và /data/*.json
 *      -> Luôn lấy state mới nhất khi trực tuyến; ngoại tuyến lấy cache tức thì.
 *   2. Stale-While-Revalidate: Cho file tĩnh (.js, .css, .html, .png, .woff2, ...)
 *      -> Tốc độ phản hồi tức thời từ cache, âm thầm cập nhật bản mới ngầm.
 *   3. Precache an toàn bằng Promise.allSettled:
 *      -> Nạp đủ 50 Module W01 - W50 và giao diện cốt lõi; không gãy SW khi lỗi file lẻ.
 * ============================================================================
 */

const CACHE_NAME = 'pg-home-erp-v2026.11.16-v43';

// Danh mục tài nguyên cốt lõi bản Online Nhân Viên (TUYỆT ĐỐI KHÔNG CACHE MODULE CCSC ADMIN W01-W04, W38, W45)
const PRECACHE_ASSETS = [
  '/',
  '/index.html',
  '/app.js',
  '/styles.css',
  '/manifest.json',
  './',
  './index.html',
  './app.js',
  './styles.css',
  './manifest.json',
  './icon-192.png',
  './icon-512.png',
  './modules/pg_w50_master.bundle.js',
  './modules/pg_w50_master.bundle.css',
  './modules/w05_attendance_t10_matrix.js',
  './modules/w06_project_bac_phat_tracker.js',
  './modules/w07_project_anh_nam_cnc_norm.js',
  './modules/w08_pricing_3tiers_validator.js',
  './modules/w09_intersection_deduction_tool.js',
  './modules/w10_supplier_board_3ncc.js',
  './modules/w11_supplier_fitting_glass_stone.js',
  './modules/w12_three_layer_cashflow_guard.js',
  './modules/w13_red_stamp_po_approval.js',
  './modules/w14_rbac_4_portals_guard.js',
  './modules/w15_legal_brand_enforcer.js',
  './modules/w16_zalo_v6_stealth_cockpit.js',
  './modules/w17_zalo_175_groups_explorer.js',
  './modules/w18_filenoise_xor_status.js',
  './modules/w19_zalo_staging_approval_queue.js',
  './modules/w20_contracts_docx_vault.js',
  './modules/w21_quotations_excel_vault.js',
  './modules/w22_technical_drawings_pdf_vault.js',
  './modules/w23_po_zalo_2026_analytics.js',
  './modules/w24_material_catalog_search.js',
  './modules/w25_lam_giang_debt_reconciler.js',
  './modules/w26_print_a4_quotation_engine.js',
  './modules/w27_csv_excel_export_helper.js',
  './modules/w28_offline_sync_outbox.js',
  './modules/w29_command_palette_ctrl_k.js',
  './modules/w30_realtime_health_badge.js',
  './modules/w31_solid_wood_separator.js',
  './modules/w32_cnc_8categories_reference.js',
  './modules/w33_verified_entities_inspector.js',
  './modules/w34_telemetry_performance_chart.js',
  './modules/w35_zero_trust_audit_viewer.js',
  './modules/w36_customer_receivables_aging.js',
  './modules/w37_workshop_productivity_kpi.js',
  './modules/w39_debt_60min_sla_timer.js',
  './modules/w40_leveldb_keyword_highlighter.js',
  './modules/w41_luxury_gold_theme_tokens.css',
  './modules/w42_print_a4_stylesheet.css',
  './modules/w43_keyboard_shortcuts_manager.js',
  './modules/w44_data_integrity_guard.js',
  './modules/w46_mkt_safety_monitor_widget.js',
  './modules/w47_audit_trail_timeline.js',
  './modules/w48_delta_cursor_inspector.js',
  './modules/w49_cloud_backup_snapshot.js',
  './modules/w50_master_hub_loader.js',
  './modules/w51_luxury_3d_showroom.js',
  './modules/w52_cad_bom_instant_quote.js',
  './modules/w53_zalo_hybrid_rag_copilot.js',
  './modules/w54_einvoice_3way_audit.js',
  './modules/w55_workshop_oee_dashboard.js',
  './modules/w56_realtime_crdt_client.js',
  './modules/w57_cnc_nesting_qr_offcut.js',
  './vendor/chart.umd.min.js',
  './vendor/fontawesome.all.min.css',
  './vendor/webfonts/fa-solid-900.woff2',
  './vendor/webfonts/fa-regular-400.woff2',
  './vendor/webfonts/fa-brands-400.woff2'
];

/**
 * 1. SỰ KIỆN CÀI ĐẶT (INSTALL)
 * Áp dụng Promise.allSettled để đảm bảo nếu 1 file lẻ không tải được thì Service Worker
 * vẫn cài đặt thành công, không bao giờ làm đứt gãy hệ thống offline của Bố.
 */
self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then(async (cache) => {
      console.log(`[PWA] Đang kích hoạt precache an toàn cho PG Home ERP (${CACHE_NAME})...`);
      
      const uniqueTargets = Array.from(new Set(PRECACHE_ASSETS));
      const precachePromises = uniqueTargets.map(async (url) => {
        try {
          const response = await fetch(url, { cache: 'no-cache' });
          if (response && (response.ok || response.type === 'opaque')) {
            await cache.put(url, response);
            return { url, status: 'ok' };
          } else {
            console.warn(`[PWA] Bỏ qua precache ${url} (HTTP ${response ? response.status : 'n/a'})`);
            return { url, status: 'warn' };
          }
        } catch (fetchErr) {
          console.warn(`[PWA] Lỗi mạng khi precache ${url}:`, fetchErr.message);
          return { url, status: 'error' };
        }
      });

      const settlement = await Promise.allSettled(precachePromises);
      const successCount = settlement.filter(
        (r) => r.status === 'fulfilled' && r.value.status === 'ok'
      ).length;
      console.log(`[PWA] Hoàn tất nạp precache: ${successCount}/${uniqueTargets.length} mục thành công.`);
    }).then(() => self.skipWaiting())
  );
});

/**
 * 2. SỰ KIỆN KÍCH HOẠT (ACTIVATE)
 * Tự động dọn dẹp các cache phiên bản cũ và chiếm quyền kiểm soát ngay lập tức
 */
self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) => {
      return Promise.all(
        keys.filter((k) => k !== CACHE_NAME).map((k) => {
          console.log(`[PWA] Dọn dẹp cache cũ không còn sử dụng: ${k}`);
          return caches.delete(k);
        })
      );
    }).then(() => self.clients.claim())
  );
});

/**
 * KIỂM TRA ĐIỀU KIỆN NETWORK-FIRST
 * Áp dụng cho:
 * - /api/load-state, /api/live-state
 * - /data/*.json
 * - Các file dữ liệu JSON thực tế (ngoại trừ manifest.json)
 */
function isNetworkFirstRequest(pathname) {
  if (pathname.startsWith('/api/') || pathname.includes('/api/')) {
    return true;
  }
  if (pathname.includes('/data/')) {
    return true;
  }
  if (pathname.endsWith('.json') && !pathname.endsWith('manifest.json')) {
    return true;
  }
  return false;
}

/**
 * CHIẾN LƯỢC: NETWORK-FIRST KÈM CACHE FALLBACK
 * Khi có mạng: Lấy dữ liệu mới nhất từ máy chủ và đồng bộ ngay vào cache.
 * Khi mất mạng (Bố đi công trình): Trả ngay bản lưu trong cache, chống màn hình trắng 100%.
 */
async function handleNetworkFirst(request) {
  try {
    const networkResponse = await fetch(request);
    if (networkResponse && networkResponse.status === 200) {
      try {
        const cache = await caches.open(CACHE_NAME);
        if (!networkResponse.bodyUsed) {
          await cache.put(request, networkResponse.clone());
        }
      } catch (cacheErr) {
        console.warn(`[PWA] Bỏ qua lỗi ghi cache cho ${request.url}:`, cacheErr.message);
      }
      return networkResponse;
    }

    // Nếu server trả về lỗi 5xx (500, 502, 503, 504), ưu tiên fallback cache đã lưu
    if (networkResponse && networkResponse.status >= 500) {
      const cached = await caches.match(request, { ignoreSearch: true }) ||
                     await caches.match(new URL(request.url).pathname);
      if (cached) {
        console.warn(`[PWA] Server lỗi ${networkResponse.status}, kích hoạt cache fallback cho: ${request.url}`);
        return cached;
      }
    }

    return networkResponse;
  } catch (error) {
    console.warn(`[PWA] Mất kết nối mạng tại công trình, kích hoạt Cache Fallback cho: ${request.url}`);
    
    // Tìm trong cache (bỏ qua query string để luôn khớp bản ghi gần nhất)
    const cachedResponse = await caches.match(request, { ignoreSearch: true });
    if (cachedResponse) {
      return cachedResponse;
    }

    // Dự phòng tìm theo đường dẫn URL pathname
    const url = new URL(request.url);
    const pathnameFallback = await caches.match(url.pathname);
    if (pathnameFallback) {
      return pathnameFallback;
    }

    // Nếu là API load-state mà chưa từng được cache trực tiếp, thử lấy bản fallback mặc định
    if (url.pathname.includes('/api/load-state')) {
      const liveStateFallback = await caches.match('/api/load-state');
      if (liveStateFallback) return liveStateFallback;
    }

    // Chống màn hình trắng và lỗi crash kết nối: Phục vụ JSON offline an toàn cho /api/ hoặc .json
    if (url.pathname.startsWith('/api/') || url.pathname.includes('/data/') || url.pathname.endsWith('.json')) {
      return new Response(JSON.stringify({
        status: 'offline_unavailable',
        offline: true,
        message: 'Hệ thống đang ngoại tuyến và chưa có bản lưu cục bộ cho yêu cầu này.'
      }), {
        status: 503,
        statusText: 'Service Unavailable (Offline)',
        headers: { 'Content-Type': 'application/json; charset=utf-8' }
      });
    }

    throw error;
  }
}

/**
 * CHIẾN LƯỢC: STALE-WHILE-REVALIDATE
 * Phục vụ các file tĩnh (.js, .css, .html, .png, .woff2, ...)
 * Trả ngay nội dung từ cache để giao diện bật lên tức thì (0ms latency),
 * đồng thời âm thầm gửi request lên mạng để cập nhật bản mới vào cache.
 */
async function handleStaleWhileRevalidate(request) {
  const cache = await caches.open(CACHE_NAME);
  const url = new URL(request.url);
  // Tôn trọng cache-busting query string (?v=...) cho file .js, .css, .html
  const hasVersionParam = url.searchParams.has('v');
  const cachedResponse = await cache.match(request, { ignoreSearch: !hasVersionParam });

  const fetchPromise = fetch(request).then(async (networkResponse) => {
    if (networkResponse && (networkResponse.status === 200 || networkResponse.type === 'opaque')) {
      try {
        if (!networkResponse.bodyUsed) {
          await cache.put(request, networkResponse.clone());
        }
      } catch (cacheErr) {
        // Bỏ qua lỗi với một số request đặc biệt không thể lưu trữ
      }
    }
    return networkResponse;
  }).catch(() => {
    // Mất mạng ngầm khi revalidate: Không gây gián đoạn phiên làm việc
    return null;
  });

  // Nếu đã có sẵn trong cache -> Phục vụ ngay lập tức
  if (cachedResponse) {
    return cachedResponse;
  }

  // Nếu chưa có trong cache -> Chờ network response
  const networkResponse = await fetchPromise;
  if (networkResponse) {
    return networkResponse;
  }

  // Fallback an toàn: Nếu đang mở trang chính mà offline và cache miss, trả về index.html
  if (request.mode === 'navigate' || (request.headers.get('accept') && request.headers.get('accept').includes('text/html'))) {
    const fallbackHtml = await cache.match('./index.html') || await cache.match('/index.html') || await cache.match('/');
    if (fallbackHtml) {
      return fallbackHtml;
    }
  }

  // Fallback an toàn cho hình ảnh tránh vỡ giao diện khi ngoại tuyến
  if (request.destination === 'image' || url.pathname.match(/\.(png|jpg|jpeg|svg|webp|gif|ico)$/i)) {
    return new Response(
      '<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"></svg>',
      { headers: { 'Content-Type': 'image/svg+xml' } }
    );
  }

  return new Response('', { status: 404, statusText: 'Offline Asset Not Cached' });
}

/**
 * 3. SỰ KIỆN ĐIỀU PHỐI MẠNG (FETCH)
 */
self.addEventListener('fetch', (event) => {
  // Chỉ xử lý các yêu cầu HTTP GET
  if (event.request.method !== 'GET') {
    return;
  }

  // Bỏ qua ngay các request ngoại lai không bắt đầu bằng http (như chrome-extension://)
  if (!event.request.url.startsWith('http')) {
    return;
  }

  // Tuyệt đối không lưu cache cho bất kỳ URL nào chứa /local_admin_vault/ hoặc /data/ccsc_ hoặc API xác thực PIN
  if (
    event.request.url.includes('/local_admin_vault/') ||
    event.request.url.includes('/data/ccsc_') ||
    event.request.url.includes('/api/verify-director-pin') ||
    event.request.url.includes('/api/auth-sign-session') ||
    event.request.url.includes('/api/local-ccsc-vault')
  ) {
    return;
  }

  // Bỏ qua các kiểm tra cache đặc thù từ extension trình duyệt
  if (event.request.cache === 'only-if-cached' && event.request.mode !== 'same-origin') {
    return;
  }

  const url = new URL(event.request.url);

  if (isNetworkFirstRequest(url.pathname)) {
    event.respondWith(handleNetworkFirst(event.request));
  } else {
    event.respondWith(handleStaleWhileRevalidate(event.request));
  }
});

/**
 * 4. SỰ KIỆN BACKGROUND SYNC (ĐỒNG BỘ OUTBOX W28 KHI CÓ MẠNG TRỞ LẠI)
 */
self.addEventListener('sync', (event) => {
  if (event.tag === 'pghome-outbox-sync') {
    event.waitUntil(
      self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clientList) => {
        clientList.forEach((client) => {
          client.postMessage({ type: 'PGHOME_TRIGGER_OUTBOX_SYNC', timestamp: Date.now() });
        });
      })
    );
  }
});

/**
 * 5. SỰ KIỆN ĐIỀU KHIỂN TỪ CLIENT (MESSAGE)
 * Cho phép Client yêu cầu cập nhật ngay (SKIP_WAITING) hoặc dọn dẹp cache (CLEAR_CACHE)
 */
self.addEventListener('message', (event) => {
  if (event.data && (event.data.type === 'SKIP_WAITING' || event.data === 'skipWaiting')) {
    self.skipWaiting();
  }
  if (event.data && event.data.type === 'CLEAR_CACHE') {
    caches.delete(CACHE_NAME).then(() => {
      console.log(`[PWA] Đã xóa cache ${CACHE_NAME} theo chỉ thị.`);
    });
  }
});
