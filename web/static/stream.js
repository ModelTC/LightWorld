// The world as the server shows it. Pictures of the UPBGE player's window arrive over a
// WebSocket and are drawn on the canvas; keys and the mouse go back the same way.

const KEYS = new Set([
    'KeyW', 'KeyA', 'KeyS', 'KeyD', 'KeyV', 'ArrowUp', 'ArrowLeft', 'ArrowDown', 'ArrowRight', 'ShiftLeft', 'ShiftRight',
]);
const RECONNECT_DELAY = 1000;
const TAP_TIME = 60;

export class Stream {
    constructor(canvas) {
        this.canvas = canvas;
        this.context = canvas.getContext('2d');
        this.socket = null;
        // Input reaches the player only while the viewer is navigating.
        this.active = false;
        this.dragging = false;
        this.held = new Set();
        this.waiting = null;
        this.decoding = false;
        this.pointer = null;
        this.connect();
    }

    connect() {
        const address = new URL('api/play', location.href);
        address.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
        const socket = this.socket = new WebSocket(address);
        socket.onmessage = event => {
            if (event.data instanceof Blob) this.show(event.data);
        };
        socket.onclose = () => {
            // The server lets go of everything a page held when its connection ends.
            this.held.clear();
            this.dragging = false;
            setTimeout(() => this.connect(), RECONNECT_DELAY);
        };
    }

    // Pictures can arrive faster than they decode; only the latest one is worth drawing.
    async show(picture) {
        this.waiting = picture;
        if (this.decoding) return;
        this.decoding = true;
        while (this.waiting) {
            const next = new Blob([this.waiting], { type: 'image/jpeg' });
            this.waiting = null;
            try {
                const bitmap = await createImageBitmap(next);
                if (this.canvas.width !== bitmap.width || this.canvas.height !== bitmap.height) {
                    this.canvas.width = bitmap.width;
                    this.canvas.height = bitmap.height;
                }
                this.context.drawImage(bitmap, 0, 0);
                bitmap.close();
            } catch { /* A picture that cannot be read is replaced by the next one. */ }
        }
        this.decoding = false;
    }

    send(message) {
        if (this.socket.readyState === WebSocket.OPEN) this.socket.send(JSON.stringify(message));
    }

    setActive(active) {
        if (this.active && !active) this.release();
        this.active = active;
    }

    release() {
        this.held.clear();
        this.dragging = false;
        this.pointer = null;
        this.send({ type: 'release' });
    }

    // Returns whether the key is one the player uses.
    key(code, down) {
        if (!KEYS.has(code)) return false;
        if (down ? this.active && !this.held.has(code) : this.held.has(code)) {
            if (down) this.held.add(code);
            else this.held.delete(code);
            this.send({ type: 'key', code, down });
        }
        return true;
    }

    tap(code) {
        if (!this.key(code, true)) return;
        setTimeout(() => this.key(code, false), TAP_TIME);
    }

    // A point of the page as a fraction of the picture, which is fitted inside the canvas.
    place(event) {
        const box = this.canvas.getBoundingClientRect();
        const scale = Math.min(box.width / this.canvas.width, box.height / this.canvas.height);
        const width = this.canvas.width * scale;
        const height = this.canvas.height * scale;
        const fraction = (offset, length) => Math.min(1, Math.max(0, offset / length));
        return {
            x: fraction(event.clientX - box.left - (box.width - width) / 2, width),
            y: fraction(event.clientY - box.top - (box.height - height) / 2, height),
        };
    }

    pointerDown(event) {
        if (!this.active) return;
        this.dragging = true;
        this.send({ type: 'move', ...this.place(event) });
        this.send({ type: 'button', down: true });
    }

    // The player only reads the pointer during a drag. One position is sent per drawn frame.
    pointerMove(event) {
        if (!this.dragging) return;
        const queued = this.pointer !== null;
        this.pointer = this.place(event);
        if (!queued) requestAnimationFrame(() => this.sendPointer());
    }

    sendPointer() {
        if (this.pointer === null) return;
        this.send({ type: 'move', ...this.pointer });
        this.pointer = null;
    }

    pointerUp() {
        if (!this.dragging) return;
        this.sendPointer();
        this.dragging = false;
        this.send({ type: 'button', down: false });
    }

    wheel(notches) {
        if (this.active) this.send({ type: 'wheel', notches });
    }
}
