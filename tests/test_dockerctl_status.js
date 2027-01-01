const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../xiaomi-nas-plugin-dockerctl/src/ui/app.js'), 'utf8');
const settle = () => new Promise(resolve => setImmediate(resolve));

test('Docker status distinguishes offline, empty and a single failed query across refreshes', async () => {
  const nodes = new Map();
  function element(id) {
    if (!nodes.has(id)) {
      nodes.set(id, {
        events: {}, classList: { contains: () => false }, querySelectorAll() { return []; },
        addEventListener(name, fn) { this.events[name] = fn; }
      });
    }
    return nodes.get(id);
  }
  let connected = false;
  let imageFailure = false;
  async function fetch(url) {
    const endpoint = url.split('/api/')[1].split('?')[0];
    let data;
    if (endpoint === 'info') {
      data = { docker_connected: connected, docker: connected ? { Server: { Version: '27.0' } } : {} };
    } else if (endpoint === 'images/pull/status') {
      data = { task: null };
    } else if (!connected || (endpoint === 'images' && imageFailure)) {
      data = { error: 'query failed', items: [] };
    } else if (endpoint === 'overview') {
      data = { containers_total: 0, containers_running: 0, volumes: 0, images: 0 };
    } else {
      data = { items: [] };
    }
    return { ok: true, json: async () => data };
  }
  vm.runInNewContext(source, {
    window: { location: { pathname: '/plugin/123/dockerctl/index.html' } },
    document: { getElementById: element, querySelectorAll: () => [] },
    fetch, setInterval() {}
  });
  await settle();
  assert.equal(element('docker-ver').textContent, 'Docker 未连接');
  assert.equal(element('stat-total').textContent, '-');
  assert.match(element('container-list').innerHTML, /查询失败/);
  element('search-box').events.input();
  assert.match(element('container-list').innerHTML, /查询失败/);

  connected = true;
  imageFailure = true;
  element('btn-refresh').events.click();
  await settle();
  assert.equal(element('docker-ver').textContent, 'Docker 27.0');
  assert.equal(element('stat-total').textContent, 0);
  assert.match(element('container-list').innerHTML, /暂无容器/);
  assert.match(element('image-list').innerHTML, /查询失败/);

  connected = false;
  element('chk-all').events.change();
  await settle();
  assert.equal(element('docker-ver').textContent, 'Docker 未连接');
  assert.match(element('container-list').innerHTML, /查询失败/);
});

// Exercise the actual card handlers against a one-row list, with no live Docker requests.
async function actions({ state = 'running', image, stopOK = true, projects, onRequest } = {}) {
  const nodes = new Map(), posts = [], requests = [];
  function element(id) {
    if (!nodes.has(id)) {
      nodes.set(id, {
        innerHTML: '', classList: new Set(), events: {},
        addEventListener(name, fn) { this.events[name] = fn; },
        click() { (this.events.click || this.onclick)({ target: this, stopPropagation() {} }); },
        getAttribute(key) {
          const value = this.innerHTML.match(new RegExp(key + '="([^"]*)"'))?.[1] || '';
          return value.replaceAll('&lt;', '<').replaceAll('&gt;', '>');
        },
        querySelectorAll(selector) {
          if (selector !== '.c-card' || !this.innerHTML.includes('class="c-card"')) return [];
          const card = element(id + '-card');
          card.innerHTML = this.innerHTML;
          card.querySelectorAll = () => [...card.innerHTML.matchAll(/data-act="(\w+)"/g)].map(([html, act]) => {
            const button = element(id + '-' + act);
            button.innerHTML = html;
            return button;
          });
          return [card];
        }
      });
      nodes.get(id).classList.remove = nodes.get(id).classList.delete;
      nodes.get(id).classList.contains = nodes.get(id).classList.has;
    }
    return nodes.get(id);
  }
  async function fetch(url, options = {}) {
    const route = url.split('/api/')[1];
    const endpoint = route.split('?')[0];
    requests.push(route);
    const custom = onRequest && onRequest(route);
    let data = { items: [] };
    if (custom !== undefined) {
      data = await custom;
    } else if (options.method === 'POST') {
      posts.push([endpoint, options.body ? JSON.parse(options.body) : null]);
      data = endpoint.endsWith('/stop') && !stopOK ? { ok: false, error: 'stop refused' } : { ok: true };
    } else if (endpoint === 'containers') {
      data.items.push({ ID: 'abc', Names: 'demo', State: state });
    } else if (endpoint === 'images' && image) {
      data.items.push(image);
    } else if (endpoint === 'compose') data.items = projects;
    else if (endpoint === 'info') data = { docker_connected: true };
    return { ok: true, json: async () => data };
  }
  const tabs = ['deploy', 'containers'].map(view => {
    const tab = element(view + '-tab');
    tab.innerHTML = 'data-view="' + view + '"';
    const clicks = [];
    tab.addEventListener = (name, fn) => { if (name === 'click') clicks.push(fn); };
    tab.click = () => clicks.forEach(fn => fn());
    return tab;
  });
  element('chk-all').checked = true;
  element('dep-image-custom').style = {};
  const select = element('dep-image');
  select.options = [];
  select.querySelector = () => null;
  select.insertBefore = opt => select.options.push(opt);
  vm.runInNewContext(source, {
    window: { location: { pathname: '/plugin/123/dockerctl/index.html' } },
    document: {
      getElementById: element,
      createElement: () => ({}),
      querySelector: s => tabs.find(tab => s === '.tab[' + tab.innerHTML + ']'),
      querySelectorAll: s => s === '.tab' ? tabs : s === '.view' ? [element('view-deploy'), element('view-containers')] : []
    },
    fetch, confirm: () => true, setTimeout() {}, clearTimeout() {}, setInterval() {}
  });
  if (image) element('btn-refresh').click();
  if (projects) element('deploy-tab').click();
  await settle();
  return { element, posts, requests };
}

test('container and image drawers show query errors instead of empty metadata', async () => {
  const image = { ID: 'def', Repository: 'demo', Tag: 'latest' };
  const { element } = await actions({ image, onRequest(route) {
    if (route === 'containers/abc' || route === 'images/def') {
      return { error: 'timeout <inspect>', detail: {} };
    }
  } });
  for (const id of ['container-list-card', 'image-list-card']) {
    element(id).click();
    await settle();
    const body = element('drawer-body').innerHTML;
    assert.match(body, /查询失败/);
    assert.match(body, /timeout &lt;inspect&gt;/);
    assert.doesNotMatch(body, /无挂载|无端口映射|基本信息/);
    element('drawer-close').click();
  }
});

test('a late log response cannot replace a different container’s logs', async () => {
  let finishFirst;
  const { element } = await actions({ onRequest(route) {
    if (route === 'containers/abc/logs?tail=300') return new Promise(resolve => { finishFirst = resolve; });
    if (route === 'containers/def/logs?tail=300') return { logs: 'second' };
  } });
  element('container-list-logs').click();
  element('drawer-x').click();
  element('container-list-card').innerHTML = 'data-id="def" data-name="new"';
  element('container-list-logs').click();
  await settle();
  finishFirst({ logs: 'first' });
  await settle();
  assert.match(element('drawer-title').textContent, /new/);
  assert.match(element('drawer-body').innerHTML, /second/);
  assert.doesNotMatch(element('drawer-body').innerHTML, /first/);
});

test('late detail failures cannot overwrite newer drawers or modify a closed drawer', async () => {
  let fail;
  const image = { ID: 'def', Repository: 'other', Tag: 'v2' };
  const { element } = await actions({ image, onRequest(route) {
    if (route === 'images/def') return new Promise((_, reject) => { fail = reject; });
    if (route === 'containers/abc') return { detail: { Name: '/demo', Mounts: [] } };
  } });
  element('image-list-card').click();
  element('drawer-close').click();
  const closed = element('drawer-body').innerHTML;
  fail(new Error('closed'));
  await settle();
  assert.equal(element('drawer-body').innerHTML, closed);
  element('image-list-card').click();
  element('drawer-x').click();
  element('container-list-card').click();
  await settle();
  fail(new Error('offline'));
  await settle();
  assert.equal(element('drawer-title').textContent, 'demo');
  assert.match(element('drawer-body').innerHTML, /无挂载/);
});

test('deployment rejects incomplete mounts and malformed extra flags without losing valid quoted arguments', async () => {
  const { element, posts } = await actions();
  element('dep-image').value = 'demo:local';
  const row = (host, container) => ({
    querySelector: selector => ({ value: selector === '.v-host' ? host : container })
  });
  const deploy = () => element('btn-deploy-run').click();
  for (const bad of [row('/data', ''), row(' ', '/app')]) {
    element('dep-volumes').querySelectorAll = () => [row('/other', '/other'), bad];
    deploy();
    assert.match(element('toast').textContent, /挂载/);
    assert.equal(posts.length, 0);
  }
  element('dep-volumes').querySelectorAll = () => [row('', ''), row(' /data ', '/app')];
  for (const bad of ['--label "open', "--label 'open", '--label dangling\\']) {
    element('dep-extra').value = bad;
    deploy();
    assert.match(element('toast').textContent, /额外参数/);
    assert.equal(posts.length, 0);
  }
  const extra = String.raw`--label "name=a \"quote\"" --label 'x=a "b"'`;
  element('dep-extra').value = extra;
  deploy();
  await settle();
  assert.equal(posts.length, 1);
  assert.equal(posts[0][0], 'deploy/run');
  assert.deepEqual(posts[0][1].volumes, [{ host: '/data', container: '/app' }]);
  assert.equal(posts[0][1].extra, extra);
});

test('CMD syntax errors prevent deployment but a quoted command is passed unchanged', async () => {
  const { element, posts } = await actions();
  element('dep-image').value = 'demo:local';
  for (const command of ["/bin/sh -c 'echo test", 'echo bad\\']) {
    element('dep-cmd').value = command;
    element('btn-deploy-run').click();
    assert.match(element('toast').textContent, /启动命令/);
    assert.equal(posts.length, 0);
  }
  const command = '/bin/sh -c "echo two words"';
  element('dep-cmd').value = command;
  element('btn-deploy-run').click();
  await settle();
  assert.equal(posts[0][1].command, command);
});

test('running shortcut issues a single filtered query and ignores a late all-containers response', async () => {
  let complete;
  const { element, requests } = await actions({ onRequest(route) {
    if (route === 'containers?all=1') return new Promise(resolve => { complete = resolve; });
  } });
  element('card-running').click();
  await settle();
  assert.equal(element('chk-all').checked, false);
  assert.deepEqual(requests.filter(s => s.startsWith('containers?')), ['containers?all=1', 'containers?all=0']);
  complete({ items: [{ ID: 'old', Names: 'stopped', State: 'exited' }] });
  await settle();
  assert.match(element('container-list').innerHTML, /data-name="demo"/);
  assert.doesNotMatch(element('container-list').innerHTML, /stopped/);
});

test('a stale filter failure cannot replace the current container list', async () => {
  let fail;
  const { element, requests } = await actions({ onRequest(route) {
    if (route === 'containers?all=0') return new Promise((_, reject) => { fail = reject; });
  } });
  const filter = element('chk-all');
  filter.checked = false;
  filter.events.change();
  filter.checked = true;
  filter.events.change();
  await settle();
  fail(new Error('offline'));
  await settle();
  assert.match(element('container-list').innerHTML, /data-name="demo"/);
  assert.equal(requests.filter(s => s === 'info').length, 1);
});

test('Compose counts returned containers separately from query failures', async () => {
  const { element } = await actions({ projects: [
    { name: 'unavailable', error: 'bad <config>', services: [] },
    { name: 'stopped', services: [] },
    { name: 'active', services: [{ ID: 'abc' }] }
  ] });
  const html = element('compose-list').innerHTML;
  assert.match(html, /查询失败/);
  assert.match(html, /bad &lt;config&gt;/);
  assert.equal(html.match(/0 个容器/g)?.length, 1);
  assert.match(html, /1 个容器/);
  for (const action of ['start', 'down', 'rmproj']) {
    assert.equal(html.split('data-act="' + action + '"').length - 1, 3);
  }
});

test('starting a saved Compose project ignores the editor and refreshes the project list', async () => {
  const { element, requests, posts } = await actions({ projects: [{ name: 'demo', services: [] }] });
  element('compose-yaml').value = 'unsaved';
  element('compose-name').value = 'another';
  element('compose-list-start').click();
  await settle();
  assert.deepEqual(posts, [['compose/demo/start', null]]);
  assert.equal(element('compose-yaml').value, 'unsaved');
  assert.equal(requests.filter(s => s === 'compose').length, 2);
});

test('refresh on the deploy tab replaces an older pending Compose query', async () => {
  let complete;
  const { element, requests } = await actions({ onRequest(route) {
    if (route !== 'compose') return;
    if (!complete) return new Promise(resolve => { complete = resolve; });
    return { items: [{ name: 'updated', services: [] }] };
  } });
  element('deploy-tab').click();
  element('btn-refresh').click();
  await settle();
  complete({ items: [] });
  await settle();
  assert.match(element('compose-list').innerHTML, /updated/);
  element('containers-tab').click();
  element('btn-refresh').click();
  await settle();
  assert.equal(requests.filter(s => s === 'compose').length, 2);
});

test('a failed or interrupted deployment reloads projects and exposes cleanup actions', async () => {
  for (const interrupted of [false, true]) {
    const projects = [];
    const { element, requests, posts } = await actions({ projects, onRequest(route) {
      if (route !== 'deploy/compose') return;
      projects.push({ name: 'demo', deployment_failed: true, services: [{ ID: 'abc' }] });
      if (interrupted) return Promise.reject(new Error('offline'));
      return { ok: false, error: 'failed' };
    } });
    element('compose-yaml').value = 'services: {}';
    element('btn-deploy-compose').click();
    await settle();
    assert.equal(element('btn-deploy-compose').disabled, false);
    assert.equal(requests.filter(s => s === 'compose').length, 2);
    const html = element('compose-list').innerHTML;
    assert.match(html, /部署未完成，请检查容器/);
    assert.match(html, /data-act="down"/);
    assert.match(html, /data-act="rmproj"/);
    element(interrupted ? 'compose-list-rmproj' : 'compose-list-down').click();
    await settle();
    assert.deepEqual(posts, [[interrupted ? 'compose/demo/remove' : 'compose/demo/down', null]]);
  }
});

test('the deploy shortcut and image menu use the same tagged name or ID', async () => {
  const ID = 'sha256:' + 'c'.repeat(64);
  for (const [Repository, Tag, ref] of [['registry.test/org/app', 'v1', 'registry.test/org/app:v1'],
                                        ['<none>', '<none>', ID], ['org/app', '<none>', ID], ['org/app', '', ID]]) {
    const { element, posts } = await actions({ image: { ID, Repository, Tag } });
    element('image-list-run').click();
    await settle();
    assert.equal(element('dep-image').value, ref);
    assert.ok(element('dep-image').innerHTML.includes('value="' + ref + '"'));
    element('btn-deploy-run').click();
    await settle();
    assert.equal(posts[0][1].image, ref);
  }
});

test('namespaced tags and dangling images are removed by JSON reference without force', async () => {
  const ID = 'sha256:' + 'b'.repeat(64);
  for (const [Repository, Tag, ref] of [['registry.test/org/app', 'v1', 'registry.test/org/app:v1'],
                                        ['<none>', '<none>', ID]]) {
    const { element, posts } = await actions({ image: { ID, Repository, Tag } });
    element('image-list-rmi').click();
    await settle();
    assert.deepEqual(posts, [['images/remove', { image: ref }]]);
  }
});

test('running, paused and restarting containers can stop, cancel or stop before removal', async () => {
  for (const state of ['running', 'paused', 'restarting']) {
    const { element, posts } = await actions({ state });
    assert.match(element('container-list').innerHTML, /data-act="stop"/);
    element('container-list-remove').click();
    assert.match(element('modal-foot').innerHTML, /btn-remove-cancel/);
    element('btn-remove-cancel').click();
    assert.equal(element('modal').classList.has('open'), false);
    assert.deepEqual(posts, []);
    element('container-list-remove').click();
    element('btn-remove-stop').click();
    await settle();
    assert.deepEqual(posts, [['containers/abc/stop', null], ['containers/abc/remove', { force: false }]]);
  }
});

test('a failed stop aborts removal and forcing removal is an explicit choice', async () => {
  const { element, posts } = await actions({ state: 'paused', stopOK: false });
  element('container-list-remove').click();
  element('btn-remove-stop').click();
  await settle();
  assert.deepEqual(posts, [['containers/abc/stop', null]]);
  assert.match(element('toast').textContent, /stop refused/);
  element('container-list-remove').click();
  element('btn-remove-force').click();
  await settle();
  assert.deepEqual(posts[1], ['containers/abc/remove', { force: true }]);
});

test('stopped containers can be removed directly after confirmation', async () => {
  const { element, posts } = await actions({ state: 'exited' });
  element('container-list-remove').click();
  await settle();
  assert.deepEqual(posts, [['containers/abc/remove', { force: false }]]);
});
