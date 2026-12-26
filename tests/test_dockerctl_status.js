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
        events: {}, querySelectorAll() { return []; },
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
async function actions({ state = 'running', image, stopOK = true, projects } = {}) {
  const nodes = new Map(), posts = [];
  function element(id) {
    if (!nodes.has(id)) {
      nodes.set(id, {
        innerHTML: '', classList: new Set(), events: {},
        addEventListener(name, fn) { this.events[name] = fn; },
        click() { (this.events.click || this.onclick)({ stopPropagation() {} }); },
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
    }
    return nodes.get(id);
  }
  async function fetch(url, options = {}) {
    const endpoint = url.split('/api/')[1].split('?')[0];
    let data = { items: [] };
    if (options.method === 'POST') {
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
  vm.runInNewContext(source, {
    window: { location: { pathname: '/plugin/123/dockerctl/index.html' } },
    document: { getElementById: element, querySelectorAll: s => s === '.tab' ? [element('deploy-tab')] : [] },
    fetch, confirm: () => true, setTimeout() {}, clearTimeout() {}, setInterval() {}
  });
  if (image) element('btn-refresh').click();
  if (projects) {
    element('deploy-tab').innerHTML = 'data-view="deploy"';
    element('deploy-tab').click();
  }
  await settle();
  return { element, posts };
}

test('a Compose query failure is distinct from a project with no running services', async () => {
  const { element } = await actions({ projects: [
    { name: 'unavailable', error: 'bad <config>', services: [] },
    { name: 'stopped', services: [] },
    { name: 'active', services: [{ ID: 'abc' }] }
  ] });
  const html = element('compose-list').innerHTML;
  assert.match(html, /查询失败/);
  assert.match(html, /bad &lt;config&gt;/);
  assert.equal(html.match(/0 个服务/g)?.length, 1);
  assert.match(html, /1 个服务/);
  for (const action of ['down', 'rmproj']) {
    assert.equal(html.split('data-act="' + action + '"').length - 1, 3);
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
