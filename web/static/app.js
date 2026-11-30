// LightWorld's browser frontend: the panels and request flow of the macOS app
// (native/LightWorld.swift), around the world that the server's UPBGE player draws.

import { Stream } from './stream.js';

const $ = id => document.getElementById(id);
const UNTITLED = 'Untitled World';
const MAX_PROMPT = 2000;
const WHEEL_NOTCH = 100;
const TINTS = { healthy: 'var(--healthy)', working: 'var(--working)', failed: 'var(--failed)', editing: 'var(--editing)' };
const STAGE_LABELS = {
    viewer: '相机', render_before: '渲染', model: 'API', visual_plan: 'API', audit: 'API', visual_audit: 'API',
    export: 'Blender', audit_retry: '重试', visual_retry: '重试', review_retry: '重试',
};
const CHANGE_LABELS = [['added', '新增'], ['updated', '更新'], ['removed', '移除']];
const SETTING_LABELS = { title: '世界名称', ground: '地面', lighting: '光照', spawn: '出生点' };
const DIRECTIONS = ['前方', '右前方', '右侧', '右后方', '后方', '左后方', '左侧', '左前方'];
const ICONS = {
    pencil: 'M11.6 1.6a1.6 1.6 0 0 1 2.3 0l.5.5a1.6 1.6 0 0 1 0 2.3l-8.6 8.6-3.5.8.8-3.5zM10.4 3.6l2 2',
    hourglass: 'M3.5 1.5h9v2.2c0 1.6-1.2 2.6-2.6 3.6-.5.4-.5 1 0 1.4 1.4 1 2.6 2 2.6 3.6v2.2h-9v-2.2c0-1.6 1.2-2.6 2.6-3.6.5-.4.5-1 0-1.4C4.7 6.3 3.5 5.3 3.5 3.7z',
    gear: 'M6.9 1.2h2.2l.4 1.8 1.1.5 1.6-1 1.5 1.6-1 1.6.5 1.1 1.8.4v2.2l-1.8.4-.5 1.1 1 1.6-1.6 1.5-1.5-1-1.1.5-.4 1.8H6.9l-.4-1.8-1.1-.5-1.6 1-1.5-1.6 1-1.6-.5-1.1-1.8-.4V6.9l1.8-.4.5-1.1-1-1.6 1.6-1.5 1.5 1 1.1-.5zM8 5.7a2.3 2.3 0 1 0 0 4.6 2.3 2.3 0 0 0 0-4.6z',
};

async function request(method, path, body, headers = {}) {
    const options = { method, headers: { ...headers } };
    if (body instanceof Blob) {
        options.body = body;
    } else if (body !== undefined) {
        options.headers['Content-Type'] = 'application/json';
        options.body = JSON.stringify(body);
    }
    let response;
    try {
        response = await fetch('api/' + path, options);
    } catch {
        throw new Error('无法连接 LightWorld 服务。');
    }
    const result = await response.json().catch(() => ({}));
    if (!response.ok) {
        const error = new Error(result.error || `请求失败（HTTP ${response.status}）。`);
        error.status = response.status;
        throw error;
    }
    return result;
}

function clockTime(milliseconds) {
    return new Date(milliseconds).toLocaleTimeString('en-GB', { hour12: false });
}

function fileSize(bytes) {
    return bytes < 1048576 ? `${Math.max(1, Math.round(bytes / 1024))} KB` : `${(bytes / 1048576).toFixed(1)} MB`;
}

class App {
    constructor() {
        this.canvas = $('view');
        this.stream = new Stream(this.canvas);
        this.thirdPerson = true;
        this.session = null;
        this.sequence = 0;
        this.settings = { configured: false, base_url: '', model: '', key_hint: '' };
        this.worldName = UNTITLED;
        this.worldFile = null;
        this.busy = false;
        this.saving = false;
        this.fatal = null;
        this.typing = false;
        this.dialog = null;
        this.sceneReady = false;
        this.requestPose = null;
        this.requestKind = null;
        this.pendingPrompt = null;
        this.statusText = null;
        this.offeredSettings = false;
        this.wheelTravel = 0;
        this.bind();
    }

    async start() {
        const state = await request('GET', 'state');
        this.session = state.session;
        this.applyState(state);
        for (const record of state.log) this.handle(record, true);
        this.sequence = state.sequence;
        this.connect();
        if (state.phase === 'ready' || state.phase === 'busy') this.showWorld();
        this.refresh();
    }

    applyState(state) {
        this.settings = state.settings;
        this.worldName = state.world_name;
        this.worldFile = state.world_file;
        this.busy = state.phase === 'busy';
        this.saving = state.saving;
        this.thirdPerson = state.third_person;
        if (state.phase === 'fatal') this.showFatal(state.fatal);
    }

    connect() {
        const events = new EventSource('api/events?after=' + this.sequence);
        let lost = false;
        events.onmessage = message => this.handle(JSON.parse(message.data));
        events.onerror = () => {
            lost = true;
            if (!this.fatal) this.notice('与 LightWorld 服务的连接已断开，正在重试…');
        };
        events.onopen = async () => {
            this.notice(null);
            if (!lost) return;
            lost = false;
            // A restarted server has a new session and a blank world.
            const state = await request('GET', 'state').catch(() => null);
            if (state && state.session !== this.session) location.reload();
        };
    }

    // Records from the server drive the log and the request state.

    handle(record, replay = false) {
        if (record.seq <= this.sequence) return;
        this.sequence = record.seq;
        const time = record.time;
        switch (record.type) {
            case 'boot':
                this.showWorld();
                break;
            case 'view':
                this.thirdPerson = record.third_person;
                break;
            case 'begin':
                this.busy = true;
                this.requestPose = record.position ? { position: record.position, yaw: record.yaw } : null;
                this.requestKind = record.kind;
                this.statusText = null;
                $('log-body').replaceChildren();
                this.expandLog(true);
                if (record.kind === 'design') this.log(time, '提示词', record.prompt, 'editing');
                else this.log(time, '打开世界', `正在打开“${record.name}”…`, 'working');
                this.status('working');
                break;
            case 'stage': {
                if (record.phase === 'boot' || record.phase === 'received') break;
                const tint = record.level === 'warning' || record.level === 'error' ? 'failed' : 'working';
                const label = STAGE_LABELS[record.phase];
                if (label) this.log(time, label, record.message, tint);
                this.statusText = record.message;
                this.status(tint);
                break;
            }
            case 'published':
                this.logChanges(time, record.changes);
                this.worldName = record.world_name;
                if (record.kind === 'open') this.worldFile = null;
                this.finish(time, record.kind);
                break;
            case 'error': {
                const label = record.kind === 'open' ? '打开失败' : STAGE_LABELS[record.phase] || '错误';
                this.log(time, label, record.message, 'failed');
                this.log(time, 'LightWorld', record.kind === 'open' ? '当前世界保持不变。' : '请修改提示词后重新发送。', 'failed');
                this.expandLog(true);
                this.status('failed');
                this.busy = false;
                if (!replay && record.kind === 'design') this.restorePrompt();
                break;
            }
            case 'saved':
                this.saving = false;
                this.worldName = record.world_name;
                this.worldFile = record.world_name + '.blend';
                this.log(time, '保存世界', record.message, 'healthy');
                this.status('healthy');
                break;
            case 'save_error':
                this.saving = false;
                this.log(time, '保存失败', record.message, 'failed');
                this.expandLog(true);
                this.status('failed');
                break;
            case 'fatal':
                this.showFatal(record.message);
                break;
        }
        this.refresh();
    }

    finish(time, kind) {
        this.busy = false;
        this.pendingPrompt = null;
        if (kind === 'open') {
            this.log(time, '打开世界', '世界已打开，漫游已恢复。', 'healthy');
        } else {
            this.log(time, '结果', '设计已应用，漫游已恢复。', 'healthy');
            this.expandLog(false);
        }
        this.status('healthy');
        this.refresh();
    }

    logChanges(time, changes) {
        if (!changes) return;
        for (const [key, label] of CHANGE_LABELS) {
            for (const item of changes[key] || []) {
                let line = item.id;
                if (Array.isArray(item.position) && item.position.length === 3) {
                    const [x, y, z] = item.position;
                    line += ` · X ${x.toFixed(1)} m / Y ${y.toFixed(1)} m / Z ${z.toFixed(1)} m`;
                    const direction = this.relativeLocation(x, y);
                    if (direction) line += ' · ' + direction;
                }
                this.log(time, label, line, 'healthy');
            }
        }
        for (const item of changes.settings || []) {
            this.log(time, '更新', SETTING_LABELS[item.field] || item.label, 'healthy');
        }
    }

    // Where a change is, relative to the viewer when the request was sent.
    relativeLocation(x, y) {
        const pose = this.requestPose;
        if (!pose) return null;
        const dx = x - pose.position[0];
        const dy = y - pose.position[1];
        const distance = Math.hypot(dx, dy);
        if (distance < 0.75) return '就在你身边';
        const forward = -dx * Math.sin(pose.yaw) + dy * Math.cos(pose.yaw);
        const right = dx * Math.cos(pose.yaw) + dy * Math.sin(pose.yaw);
        const sector = (Math.round(Math.atan2(right, forward) / (Math.PI / 4)) + 8) % 8;
        return `${DIRECTIONS[sector]} ${distance.toFixed(1)} 米`;
    }

    log(time, tag, message, tint) {
        const body = $('log-body');
        const follow = body.scrollHeight - body.scrollTop - body.clientHeight <= 20;
        const line = document.createElement('p');
        const label = document.createElement('span');
        label.className = 'tag';
        label.style.color = `color-mix(in srgb, ${TINTS[tint]} 64%, white)`;
        label.textContent = `${clockTime(time)}  ${tag}`;
        line.append(label, message);
        body.append(line);
        if (follow) body.scrollTop = body.scrollHeight;
    }

    problem(message) {
        this.log(Date.now(), '提示', message, 'failed');
        this.expandLog(true);
        this.status('failed');
    }

    status(tint) {
        $('log-dot').style.background = TINTS[tint];
    }

    expandLog(expanded) {
        const panel = $('log');
        panel.classList.toggle('collapsed', !expanded);
        $('log-toggle').title = expanded ? '隐藏日志' : '显示日志';
        if (expanded) $('log-body').scrollTop = $('log-body').scrollHeight;
    }

    notice(message) {
        $('notice').hidden = !message;
        $('notice').textContent = message || '';
    }

    showFatal(message) {
        this.fatal = message || 'LightWorld could not start.';
        $('fatal-message').textContent = this.fatal;
        $('fatal').hidden = false;
        $('loading').classList.add('done');
        this.closeDialog();
    }

    // The world. The player is already showing it; the panels appear once it is ready.

    showWorld() {
        if (this.sceneReady) return;
        this.sceneReady = true;
        $('loading').classList.add('done');
        for (const id of ['toolbar', 'log', 'prompt']) $(id).hidden = false;
        this.refresh();
        if (!this.settings.configured && !this.offeredSettings) {
            this.offeredSettings = true;
            this.showSettings();
        }
    }

    // Panels.

    get editable() {
        return this.sceneReady && !this.dialog && !this.busy && !this.fatal && this.settings.configured;
    }

    refresh() {
        this.stream.setActive(!(this.typing || this.dialog !== null || this.busy || !this.sceneReady || this.fatal));
        if (!this.stream.active) this.canvas.classList.remove('dragging');

        const text = $('prompt-text');
        const editable = this.editable;
        text.readOnly = !editable;
        let mode = 'roaming';
        let icon = 'pencil';
        let placeholder = '描述你想创建或修改的内容…';
        if (!this.settings.configured) {
            mode = 'setup';
            icon = 'gear';
            placeholder = '请先打开“模型设置”填写 API 信息';
        } else if (this.typing && editable) {
            mode = 'typing';
        } else if (this.busy) {
            mode = 'paused';
            icon = 'hourglass';
            placeholder = this.statusText || (this.requestKind === 'open' ? '正在打开世界，漫游已暂停…' : '正在处理设计，漫游已暂停…');
        }
        $('prompt').className = mode;
        $('mode-icon').firstElementChild.setAttribute('d', ICONS[icon]);
        text.placeholder = placeholder;
        $('send-button').disabled = !(editable && !this.saving && text.value.trim());

        const worldAvailable = this.sceneReady && !this.saving && !this.dialog && !this.fatal;
        $('view-button').disabled = $('save-button').disabled = $('open-button').disabled = !(worldAvailable && !this.busy);
        $('settings-button').disabled = !(this.sceneReady && !this.dialog && !this.fatal);
        const other = this.thirdPerson ? '第一人称' : '第三人称';
        $('view-label').textContent = this.thirdPerson ? '第三人称' : '第一人称';
        $('view-button').title = `切换到${other}（V）`;
        const name = this.worldName === UNTITLED && !this.worldFile ? '未命名世界' : this.worldName;
        $('world-name').textContent = name;
        $('world-name').title = name;
        document.title = `${name} · LightWorld`;
    }

    resizePrompt() {
        const text = $('prompt-text');
        text.style.height = '28px';
        text.style.height = Math.min(144, Math.max(28, text.scrollHeight)) + 'px';
    }

    restorePrompt() {
        if (this.pendingPrompt === null) return;
        const text = $('prompt-text');
        if (!text.value) text.value = this.pendingPrompt;
        this.pendingPrompt = null;
        this.resizePrompt();
    }

    async submit() {
        const text = $('prompt-text');
        const prompt = text.value.trim();
        if (!prompt || !this.editable || this.saving) return;
        if ([...prompt].length > MAX_PROMPT) {
            this.problem('提示词最多 2,000 个字符。');
            return;
        }
        this.pendingPrompt = text.value;
        text.value = '';
        this.resizePrompt();
        text.blur();
        this.busy = true;
        this.requestKind = 'design';
        this.statusText = null;
        this.refresh();
        try {
            await request('POST', 'submit', { prompt });
        } catch (error) {
            this.busy = false;
            this.restorePrompt();
            this.problem(error.message);
            this.refresh();
        }
    }

    openDialog(name) {
        $('prompt-text').blur();
        this.dialog = name;
        $('dialogs').hidden = false;
        for (const id of ['settings-dialog', 'open-dialog', 'save-dialog']) $(id).hidden = id !== name + '-dialog';
        this.refresh();
    }

    closeDialog() {
        if (this.dialog === null) return;
        this.dialog = null;
        $('dialogs').hidden = true;
        this.refresh();
        this.canvas.focus();
    }

    dialogStatus(id, message, error = false) {
        const status = $(id);
        status.hidden = !message;
        status.textContent = message || '';
        status.classList.toggle('error', error);
    }

    showSettings() {
        if (this.dialog !== null || !this.sceneReady || this.fatal) return;
        $('settings-key').value = '';
        $('settings-key').placeholder = this.settings.configured ? `已保存（${this.settings.key_hint}），留空则不修改` : '';
        $('settings-url').value = this.settings.base_url;
        $('settings-model').value = this.settings.model;
        $('settings-cancel').textContent = this.settings.configured ? '取消' : '跳过';
        this.dialogStatus('settings-status', null);
        this.openDialog('settings');
        (this.settings.configured ? $('settings-model') : $('settings-key')).focus();
    }

    async saveSettings() {
        $('settings-save').disabled = true;
        this.dialogStatus('settings-status', '正在保存…');
        try {
            this.settings = await request('PUT', 'settings', {
                api_key: $('settings-key').value, base_url: $('settings-url').value, model: $('settings-model').value,
            });
            $('settings-key').value = '';
            this.closeDialog();
        } catch (error) {
            this.dialogStatus('settings-status', error.message, true);
        } finally {
            $('settings-save').disabled = false;
        }
    }

    async showOpen() {
        if ($('open-button').disabled) return;
        this.dialogStatus('open-status', null);
        $('world-list').replaceChildren();
        this.openDialog('open');
        try {
            const { folder, worlds } = await request('GET', 'worlds');
            $('world-folder').textContent = `服务器上的世界文件夹：${folder}`;
            const items = worlds.map(world => {
                const item = document.createElement('li');
                const button = document.createElement('button');
                button.type = 'button';
                const name = document.createElement('span');
                name.className = 'name';
                name.textContent = world.name;
                const detail = document.createElement('span');
                detail.className = 'detail';
                detail.textContent = `${new Date(world.modified).toLocaleString('zh-CN', { hour12: false })} · ${fileSize(world.size)}`;
                button.append(name, detail);
                button.addEventListener('click', () => this.openWorld({ name: world.name }));
                item.append(button);
                return item;
            });
            if (!items.length) {
                const empty = document.createElement('li');
                empty.className = 'empty';
                empty.textContent = '这个文件夹里还没有保存的世界。';
                items.push(empty);
            }
            $('world-list').replaceChildren(...items);
        } catch (error) {
            this.dialogStatus('open-status', error.message, true);
        }
    }

    async openWorld({ name, file }) {
        this.closeDialog();
        this.busy = true;
        this.requestKind = 'open';
        this.statusText = null;
        this.refresh();
        try {
            if (file) {
                const details = encodeURIComponent(JSON.stringify({ name: file.name }));
                await request('POST', 'upload', file.slice(0, file.size, 'application/octet-stream'), { 'X-LightWorld-Open': details });
            } else {
                await request('POST', 'open', { name });
            }
        } catch (error) {
            this.busy = false;
            this.problem(error.message);
            this.refresh();
        }
    }

    async showSave() {
        if ($('save-button').disabled) return;
        const name = this.worldFile ? this.worldFile.replace(/\.blend$/i, '') : this.worldName;
        $('save-name').value = name;
        this.dialogStatus('save-status', null);
        $('save-folder').textContent = '';
        this.openDialog('save');
        $('save-name').select();
        request('GET', 'worlds').then(({ folder }) => {
            $('save-folder').textContent = `保存到服务器上的文件夹：${folder}`;
        }).catch(() => {});
    }

    async saveWorld(overwrite = false) {
        const name = $('save-name').value;
        // A quick save can be reported as finished before this request returns.
        this.saving = true;
        try {
            await request('POST', 'save', { name, overwrite });
            this.closeDialog();
        } catch (error) {
            this.saving = false;
            if (error.status === 412 && confirm(`已存在名为“${name.trim()}”的世界，要覆盖它吗？`)) {
                await this.saveWorld(true);
            } else if (error.status !== 412) {
                this.dialogStatus('save-status', error.message, true);
            }
        }
    }

    // Input.

    releaseInput() {
        this.stream.release();
        this.canvas.classList.remove('dragging');
    }

    bind() {
        const text = $('prompt-text');
        const canvas = this.canvas;

        window.addEventListener('blur', () => this.releaseInput());
        document.addEventListener('visibilitychange', () => {
            if (document.hidden) this.releaseInput();
        });

        window.addEventListener('keydown', event => {
            const command = event.ctrlKey || event.metaKey;
            if (this.dialog !== null) {
                if (event.key === 'Escape') this.closeDialog();
                return;
            }
            if (command && !event.altKey) {
                const shortcut = { KeyS: () => this.showSave(), KeyO: () => this.showOpen(), Comma: () => this.showSettings() }[event.code];
                if (shortcut) {
                    event.preventDefault();
                    this.releaseInput();
                    shortcut();
                }
                return;
            }
            const tag = event.target instanceof HTMLElement ? event.target.tagName : '';
            if (this.typing || event.altKey || ['INPUT', 'TEXTAREA', 'SELECT'].includes(tag)) return;
            const onControl = tag === 'BUTTON' || tag === 'A';
            if (event.code === 'Enter' || event.code === 'Space') {
                // Return starts a prompt, unless it is pressing a focused button.
                if (onControl) return;
                if (event.code === 'Enter' && this.editable) text.focus();
                event.preventDefault();
            } else if (this.stream.key(event.code, true) && event.code.startsWith('Arrow')) {
                event.preventDefault();
            }
        });
        window.addEventListener('keyup', event => this.stream.key(event.code, false));

        canvas.addEventListener('pointerdown', event => {
            if (event.button !== 0) return;
            // A click on the world leaves the prompt and keeps its draft.
            if (document.activeElement === text) text.blur();
            canvas.focus();
            canvas.setPointerCapture(event.pointerId);
            this.stream.pointerDown(event);
            canvas.classList.toggle('dragging', this.stream.dragging);
        });
        canvas.addEventListener('pointermove', event => this.stream.pointerMove(event));
        for (const type of ['pointerup', 'pointercancel']) {
            canvas.addEventListener(type, () => {
                this.stream.pointerUp();
                canvas.classList.remove('dragging');
            });
        }
        canvas.addEventListener('wheel', event => {
            event.preventDefault();
            if (event.ctrlKey || !this.stream.active) return;
            const scale = event.deltaMode === 1 ? 33 : event.deltaMode === 2 ? 400 : 1;
            if (this.wheelTravel * event.deltaY < 0) this.wheelTravel = 0;
            this.wheelTravel += event.deltaY * scale;
            // A mouse wheel notch moves the viewer; trackpad scrolling adds up to notches.
            while (Math.abs(this.wheelTravel) >= WHEEL_NOTCH) {
                const direction = Math.sign(this.wheelTravel);
                this.stream.wheel(-direction);
                this.wheelTravel -= direction * WHEEL_NOTCH;
            }
        }, { passive: false });
        canvas.addEventListener('contextmenu', event => event.preventDefault());

        $('prompt').addEventListener('click', event => {
            if (event.target === $('send-button')) return;
            if (!this.settings.configured) this.showSettings();
            else if (this.editable) text.focus();
        });
        $('prompt').addEventListener('submit', event => {
            event.preventDefault();
            this.submit();
        });
        text.addEventListener('focus', () => {
            if (!this.editable) {
                text.blur();
                return;
            }
            this.typing = true;
            this.releaseInput();
            this.refresh();
        });
        text.addEventListener('blur', () => {
            this.typing = false;
            this.refresh();
        });
        text.addEventListener('input', () => {
            this.resizePrompt();
            this.refresh();
        });
        text.addEventListener('keydown', event => {
            // Leave Return alone while an input method is composing text.
            if (event.isComposing || event.keyCode === 229) return;
            if (event.key === 'Enter' && !event.shiftKey) {
                event.preventDefault();
                this.submit();
            } else if (event.key === 'Escape') {
                text.blur();
                canvas.focus();
            }
        });

        $('view-button').addEventListener('click', () => {
            this.stream.tap('KeyV');
            canvas.focus();
        });
        $('open-button').addEventListener('click', () => this.showOpen());
        $('save-button').addEventListener('click', () => this.showSave());
        $('settings-button').addEventListener('click', () => this.showSettings());
        $('log-toggle').addEventListener('click', () => this.expandLog($('log').classList.contains('collapsed')));

        $('dialogs').addEventListener('pointerdown', event => {
            if (event.target === $('dialogs')) this.closeDialog();
        });
        $('settings-dialog').addEventListener('submit', event => {
            event.preventDefault();
            this.saveSettings();
        });
        $('settings-cancel').addEventListener('click', () => this.closeDialog());
        $('open-cancel').addEventListener('click', () => this.closeDialog());
        $('open-upload').addEventListener('click', () => $('open-file').click());
        $('open-file').addEventListener('change', () => {
            const [file] = $('open-file').files;
            $('open-file').value = '';
            if (file) this.openWorld({ file });
        });
        $('save-dialog').addEventListener('submit', event => {
            event.preventDefault();
            this.saveWorld();
        });
        $('save-cancel').addEventListener('click', () => this.closeDialog());
        $('save-download').addEventListener('click', () => setTimeout(() => this.closeDialog(), 0));
        $('fatal-reload').addEventListener('click', () => location.reload());
    }
}

const app = new App();
window.lightworld = app;
app.ready = app.start().catch(error => {
    console.error(error);
    app.showFatal(error.message);
});
