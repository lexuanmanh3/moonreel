"""Chạy bằng python tests/test_proxy_ui.py. Dùng Chromium tách biệt và API giả."""
import html
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


MOCK = """
<script>
const fixtures = [{id:'a', label:'Một'}, {id:'b', label:'Hai'}];
let lastRequest;
const reply = data => new Response(JSON.stringify(data));
window.fetch = async (url, options) => {
  if (url === '/v1/videos') return reply({id:'missing'});
  if (url === '/v1/videos/missing') return reply({status:'completed'});
  if (url === '/admin/accounts') return reply({accounts:fixtures});
  if (url === '/admin/profiles'){
    const p = JSON.parse(options.body);
    const a = {id:'c', label:p.name, cookie_count:0,
      proxy:{name:p.name, protocol:'http', enabled:true, host:'192.0.2.1',port:8080}};
    fixtures.push(a);
    return reply({account:a});
  }
  if (url.endsWith('/login/start')) return reply({aid:'c',active:true,state:'waiting',message:'Lưu phiên'});
  if (url.endsWith('/login/cancel')) return reply({aid:'c',active:false,state:'cancelled'});
  if (!url.includes('/proxy')) return reply({});
  lastRequest = {url, method:options.method, input:JSON.parse(options.body || '{}')};
  const account = fixtures.find(a => url.startsWith('/admin/accounts/' + a.id + '/'));
  if (url.endsWith('/change-ip/start')){
    account.proxy.change_id = 'fixture-change';
    return reply({proxy:account.proxy});
  }
  if (url.endsWith('/change-ip/preview')) return reply({
    previous_ip:account.proxy.last_test.ip, candidate:account.proxy,
    result:{ip:'203.0.113.25',country:'Canada',latency_ms:34}
  });
  if (url.endsWith('/change-ip/confirm')){
    account.proxy.change_id = null;
    account.proxy.last_test = {ok:true,ip:lastRequest.input.expected_ip,country:'Canada'};
    account.proxy.last_muse_test = null;
    return reply({proxy:account.proxy, message:'OK'});
  }
  if (options.method === 'PUT'){
    const p = lastRequest.input;
    account.proxy = {name:p.name, enabled:p.enabled, protocol:'socks5', host:'192.0.2.1',
      port:1080, username:p.clear_password ? '' : 'user', has_password:!p.clear_password};
    return reply({proxy:account.proxy});
  }
  if (options.method === 'DELETE'){
    account.proxy = null;
    return reply({ok:true});
  }
  if (url.endsWith('/test')) return reply(account.proxy.last_test = {
    ok:true, message:'OK', country:'United States', ip:'203.0.113.10', latency_ms:72, checked_at:1
  });
  return reply(account.proxy.last_muse_test = {ok:false, message:'Cookie hết hạn', checked_at:1});
};
</script>
"""

CHECK = """
<script>
(async () => {
  const assert = (ok, message) => { if (!ok) throw new Error(message); };
  const click = async id => {
    $(id).click();
    await new Promise(resolve => setTimeout(resolve, 10));
  };
  await loadPool();
  document.querySelector('[data-account="b"]').click();
  assert($('tab-proxy').classList.contains('active') && $('proxyAccount').value === 'b', 'select');
  assert($('proxyTest').disabled && $('proxyDelete').disabled, 'no proxy');
  const secret = crypto.randomUUID();
  $('proxyName').value = '<img src=x>';
  $('proxyQuick').value = 'socks5://user:' + secret + '@192.0.2.1:1080';
  $('proxyQuick').dispatchEvent(new Event('input', {bubbles:true}));
  await loadPool();
  assert($('proxyQuick').value.includes(secret) && $('proxyHost').disabled, 'refresh');
  await click('proxySave');
  assert(lastRequest.url === '/admin/accounts/b/proxy' && lastRequest.method === 'PUT', 'save');
  assert(lastRequest.input.quick.includes(secret) && !('host' in lastRequest.input), 'quick');
  assert(!$('proxyQuick').value && !$('proxyPassword').value && !localStorage.length, 'credentials');
  assert(!document.querySelector('#tab-proxy img'), 'safe text');
  await click('proxyTest');
  assert($('proxyIp').textContent === '203.0.113.10' && $('proxyCountry').textContent === 'United States'
    && $('proxyLatency').textContent === '72 ms', 'ip test');
  await click('proxyTestMuse');
  assert(lastRequest.url.endsWith('/test-muse') && $('proxyMuseResult').textContent.includes('Cookie')
    && $('proxyMuseStatus').classList.contains('bad'), 'Muse error');
  await click('ipStart');
  assert(!$('ipPanel').hidden && $('proxyTestMuse').disabled && $('loginBlock').hidden, 'pause');
  await click('ipCheck');
  assert($('ipPreview').textContent.includes('203.0.113.10 → 203.0.113.25') && !$('ipConfirm').hidden, 'preview');
  await click('ipConfirm');
  assert($('ipPanel').hidden && $('proxyIp').textContent === '203.0.113.25' && !$('loginBlock').hidden, 'confirm');
  await click('proxyEnabled');
  assert($('proxyTest').disabled && $('proxyTestMuse').disabled, 'unsaved changes');
  await click('proxySave');
  assert(!lastRequest.input.enabled && lastRequest.input.password === '' &&
    lastRequest.input.port === 1080 && !lastRequest.input.clear_password, 'disable');
  await click('proxyClear');
  await click('proxySave');
  assert(lastRequest.input.clear_password && !lastRequest.input.password &&
    !lastRequest.input.username && !$('proxyUser').value, 'clear credentials');
  selectProxyAccount('a');
  assert(!$('proxyHost').value && $('proxyTest').disabled, 'account isolation');
  selectProxyAccount('b');
  window.confirm = () => false;
  await click('proxyDelete');
  assert(!$('proxyDelete').disabled, 'cancel delete');
  window.confirm = () => true;
  await click('proxyDelete');
  assert(lastRequest.method === 'DELETE' && $('proxyDelete').disabled, 'delete');
  await click('newProxyProfile');
  $('proxyName').value = 'Hồ sơ mới';
  $('proxyQuick').value = '192.0.2.1:8080';
  $('proxyQuick').dispatchEvent(new Event('input', {bubbles:true}));
  await click('proxySave');
  assert($('proxyAccount').value === 'c' && !$('proxyTest').disabled, 'new profile without cookies');
  assert(!$('loginStart').disabled && $('proxyTestMuse').disabled, 'login without IP test');
  await click('loginStart');
  assert(!$('loginSave').hidden && !$('loginSave').disabled && $('proxyEditor').disabled, 'manual save');
  await click('loginCancel');
  assert(!$('loginStart').hidden && !$('proxyEditor').disabled, 'cancel login');
  $('vidPrompt').value = 'test';
  await runVideo();
  assert(!$('vidBtn').disabled && $('vidRes').textContent.includes('Chưa xác minh'), 'missing video');
  document.body.dataset.check = 'PASS';
})().catch(error => document.body.dataset.check = error.message);
</script>
"""


def check():
    browser = (os.environ.get("MUSE2API_CHROMIUM") or shutil.which("chromium")
               or shutil.which("google-chrome") or r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    source = (Path(__file__).resolve().parents[1] / "admin.html").read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="muse-proxy-ui-", ignore_cleanup_errors=True) as temp:
        page = Path(temp) / "admin.html"
        page.write_text(source.replace("<script>", MOCK + "<script>", 1)
                        .replace("</body>", CHECK + "</body>"), encoding="utf-8")
        result = subprocess.run([browser, "--headless=new", "--disable-gpu", "--no-first-run",
                                 "--disable-background-networking", "--disable-extensions",
                                 "--user-data-dir=" + str(Path(temp) / "profile"),
                                 "--virtual-time-budget=2000", "--dump-dom", page.as_uri()],
                                timeout=35, capture_output=True, check=True)
        status = re.search(r'<body data-check="([^"]*)"', result.stdout.decode("utf-8"))
        assert status, "Không nhận được kết quả kiểm thử từ Chromium."
        assert status[1] == "PASS", html.unescape(status[1])
        print("PASS proxy UI (headless Chromium, mock API)")


if __name__ == "__main__":
    check()
