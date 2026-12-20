const $ = id => document.getElementById(id);

async function api(path){
  const response = await fetch(path);
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

function escapeHtml(value){
  return String(value ?? '—').replace(/[&<>"']/g, char => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[char]);
}

function setLiveStatus(live){
  const pillLive = $('pillLive');
  pillLive.textContent = live.logged_in ? 'live ✓' : (live.running ? 'đang nối lại…' : 'offline');
  pillLive.className = 'pill ' + (live.logged_in ? 'on' : (live.running ? 'retry' : 'off'));

  const pillWs = $('pillWs');
  pillWs.textContent = live.ws_connected ? 'ws ●' : 'ws ○';
  pillWs.className = 'pill ' + (live.ws_connected ? 'on' : 'off');

  const notice = $('liveNotice');
  notice.hidden = !live.last_error;
  notice.textContent = live.last_error ? `Đang thử kết nối lại: ${live.last_error}` : '';
}

async function refreshStatus(){
  const notice = $('liveNotice');
  try {
    const data = await api('/api/status');
    if (!data.ok) throw new Error('API trạng thái không khả dụng');
    setLiveStatus(data.live || {});
  } catch (error) {
    setLiveStatus({});
    notice.hidden = false;
    notice.textContent = `Không kết nối được máy chủ: ${error.message}`;
  }
}

function diceCell(round){
  const dice = String(round.dice || '');
  if (/^[1-6]{3}$/.test(dice)){
    const faces = [...dice].map(face => `<span class="die-face">${face}</span>`).join('');
    return `<div class="dice-stack"><div class="dice-faces">${faces}</div><span class="dice-total">Tổng ${escapeHtml(round.total)}</span></div>`;
  }
  return round.total == null
    ? '<span class="muted">Chưa có dữ liệu xúc xắc</span>'
    : `<span class="muted">Tổng ${escapeHtml(round.total)}</span>`;
}

function resultCell(round){
  const total = Number(round.total);
  if (Number.isFinite(total) && total >= 3 && total <= 18){
    const tai = total > 10;
    return `<span class="outcome ${tai ? 'tai' : 'xiu'}">${tai ? 'TÀI' : 'XỈU'}</span>`;
  }
  if (round.tai == null) return '<span class="muted">—</span>';
  return `<span class="outcome ${Number(round.tai) ? 'tai' : 'xiu'}">${Number(round.tai) ? 'TÀI' : 'XỈU'}</span>`;
}

function fullRoundCode(value){
  const code = String(value ?? '—');
  return `<span title="Mã phiên đầy đủ: ${escapeHtml(code)}">${escapeHtml(code)}</span>`;
}

function recordedAtCell(value){
  const timestamp = Number(value);
  if (!Number.isFinite(timestamp)) return '<span class="muted">—</span>';
  return escapeHtml(new Date(timestamp * 1000).toLocaleString('vi-VN', {
    timeZone: 'UTC'
  }));
}

function renderRows(rounds){
  return [...rounds]
    .sort((a, b) => Number(b.round_no) - Number(a.round_no))
    .slice(0, 100000)
    .map(row => {
      return `<tr>
        <td class="session-code">${fullRoundCode(row.round_no)}</td>
        <td>${diceCell(row)}</td>
        <td>${resultCell(row)}</td>
        <td>${recordedAtCell(row.seen_at)}</td>
      </tr>`;
    }).join('');
}

async function refreshMiniBoard(){
  const body = $('tbMbs');
  try {
    const response = await fetch('/api/board/mbs/rounds?limit=100000', {cache: 'no-store'});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const roundData = await response.json();
    if (roundData && roundData.ok === false) {
      throw new Error(roundData.error || 'API bàn không khả dụng');
    }
    const rounds = Array.isArray(roundData) ? roundData : (roundData.rounds || []);
    const rows = renderRows(rounds);
    body.innerHTML = rows || '<tr><td colspan="4" class="empty">Chưa có dữ liệu phiên</td></tr>';
  } catch (error) {
    body.innerHTML = `<tr><td colspan="4" class="empty">Không tải được dữ liệu: ${escapeHtml(error.message)}</td></tr>`;
  }
}

refreshStatus();
refreshMiniBoard();
setInterval(refreshStatus, 3000);
setInterval(refreshMiniBoard, 3000);
