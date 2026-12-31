import { h } from './util.js';

const API_URL = 'https://www.youtube.com/iframe_api';
const PLAY_TIMEOUT_MS = 4000;
const WATCH_MS = 200;
// Зупиняємо трохи раніше кінця, щоб YouTube не показав поверх питання схожі відео
const END_GAP_SECONDS = 0.25;
const PLAYING = 1;
const BUFFERING = 3;

export const isYoutube = (url) => url.startsWith('https://www.youtube.com/watch?');

export const parseClip = (url) => {
  const query = new URL(url).searchParams;
  return {
    id: query.get('v'),
    start: Number(query.get('start')) || 0,
    end: Number(query.get('end')) || 0,
    audio: query.get('audio') === '1',
  };
};

// Той самий вигляд посилання, що й на сервері: інший він не прийме
export const clipUrl = ({ id, start, end, audio }) => `https://www.youtube.com/watch?v=${id}`
  + (start ? `&start=${start}` : '') + (end > start ? `&end=${end}` : '') + (audio ? '&audio=1' : '');

export const youtubeThumb = (url) => `https://i.ytimg.com/vi/${parseClip(url).id}/mqdefault.jpg`;

const embedUrl = (url, params) => {
  const { id, start, end } = parseClip(url);
  const query = new URLSearchParams({ playsinline: 1, rel: 0, ...params });
  if (start) query.set('start', start);
  if (end) query.set('end', end);
  return `https://www.youtube-nocookie.com/embed/${id}?${query}`;
};

export const youtubeFrame = (url, className = '', params = {}) => h('iframe', {
  class: className,
  src: embedUrl(url, params),
  title: 'Відео з YouTube',
  allow: 'autoplay; encrypted-media; fullscreen; picture-in-picture',
  allowfullscreen: true,
  // Сайт не передає адресу сторінки назовні, а без неї YouTube відмовляється грати (помилка 153)
  referrerpolicy: 'strict-origin-when-cross-origin',
});

let api = null;
const loadApi = () => {
  api ??= new Promise((resolve, reject) => {
    window.onYouTubeIframeAPIReady = () => resolve(window.YT);
    document.head.append(h('script', { src: API_URL, onError: () => {
      api = null;
      reject(new Error('YouTube недоступний'));
    } }));
  });
  return api;
};

/*
  Плеєр YouTube з тими самими полями й подіями, що й у <video>, тому гра керує ним так само, як файлом.
  Час рахується від початку вирізаного уривка. iframe перезавантажується, коли його переносять у сторінці,
  а гра перемальовує питання щоразу, тому він живе в окремому шарі layer і лише накриває місце box.
*/
export class YoutubeMedia extends EventTarget {
  constructor(url, layer, { audio = false, controls = false } = {}) {
    super();
    this.clip = parseClip(url);
    this.audio = audio;
    this.controls = controls;
    this.readyState = 0;
    this.player = null;
    this.pendingTime = 0;
    this.wanted = false;
    this.blocked = false;
    // На обкладинці ролика часто написана відповідь, тому без кнопок YouTube вона не показується
    this.shown = controls;
    this.level = 1;
    this.silent = false;
    this.toggle = audio && controls
      ? h('button', { class: 'btn', onClick: () => (this.wanted ? this.pause() : this.play().catch(() => {})) })
      : null;
    this.box = h('div', { class: audio ? 'youtube-audio' : `youtube-box${controls ? ' is-answer' : ''}` }, this.toggle);
    this.holder = h('div', { class: `youtube-holder${controls ? ' has-controls' : ''}`, 'aria-hidden': audio ? 'true' : null },
      youtubeFrame(url, '', { enablejsapi: 1, origin: location.origin, controls: controls ? 1 : 0, disablekb: controls ? 0 : 1, fs: controls ? 1 : 0, iv_load_policy: 3 }));
    this.holder.inert = !controls || audio;
    layer.append(this.holder);
    this.drawToggle();
    this.follow();
    this.watch = setInterval(() => this.checkEnd(), WATCH_MS);
    loadApi().then((YT) => {
      if (this.removed) return;
      const player = new YT.Player(this.holder.firstChild, {
        events: {
          onReady: () => {
            this.player = player;
            this.readyState = 4;
            this.applyVolume();
            this.dispatchEvent(new Event('canplaythrough'));
            if (this.wanted) this.start();
          },
          onStateChange: ({ data }) => {
            if (data === PLAYING) {
              this.blocked = false;
              this.shown = true;
              if (this.controls) this.wanted = true;
              this.drawToggle();
              if (!this.wanted) this.player.pauseVideo();
              else this.dispatchEvent(new Event('playing'));
            }
          },
          onError: () => this.fail(),
        },
      });
    }, () => this.fail());
  }

  fail() {
    // Автор відео міг заборонити показ на інших сайтах, або його видалили
    this.failed = true;
    this.box.replaceChildren(h('p', { class: 'youtube-error' }, 'Це відео з YouTube не відтворюється'));
    this.dispatchEvent(new Event('error'));
  }

  get duration() {
    const total = this.player?.getDuration?.() || 0;
    const end = this.clip.end && total ? Math.min(this.clip.end, total) : this.clip.end || total;
    return end > this.clip.start ? end - this.clip.start : NaN;
  }

  get currentTime() {
    if (this.pendingTime !== null) return this.pendingTime;
    return Math.max(0, this.player.getCurrentTime() - this.clip.start);
  }

  set currentTime(value) {
    const time = Number.isFinite(value) ? value : 0;
    // Перемотування ще не запущеного ролика саме вмикає його, тому чекаємо play()
    if (this.pendingTime !== null) this.pendingTime = time;
    else this.player.seekTo(this.clip.start + time, true);
  }

  start() {
    if (this.pendingTime !== null) {
      this.player.seekTo(this.clip.start + this.pendingTime, true);
      this.pendingTime = null;
    }
    this.player.playVideo();
  }

  play() {
    this.wanted = true;
    this.drawToggle();
    if (this.player) this.start();
    clearTimeout(this.timer);
    // YouTube не повідомляє, що браузер заборонив звук без натискання: видно лише, що ролик так і не почався
    return new Promise((resolve, reject) => {
      this.addEventListener('playing', resolve, { once: true });
      this.timer = setTimeout(() => {
        const state = this.player?.getPlayerState();
        if (!this.player || this.failed || !this.wanted || state === PLAYING || state === BUFFERING) return;
        this.blocked = true;
        if (this.controls) this.wanted = false;
        this.drawToggle();
        reject(new DOMException('Відтворення заборонено', 'NotAllowedError'));
      }, PLAY_TIMEOUT_MS);
    });
  }

  pause() {
    this.wanted = false;
    clearTimeout(this.timer);
    this.drawToggle();
    if (this.player && [PLAYING, BUFFERING].includes(this.player.getPlayerState())) this.player.pauseVideo();
  }

  checkEnd() {
    if (this.player?.getPlayerState() !== PLAYING || this.currentTime < this.duration - END_GAP_SECONDS) return;
    this.pause();
    if (this.controls) this.currentTime = 0;
  }

  get volume() { return this.level; }

  set volume(value) {
    this.level = value;
    this.applyVolume();
  }

  get muted() { return this.silent; }

  set muted(value) {
    this.silent = value;
    this.applyVolume();
  }

  applyVolume() {
    if (!this.player) return;
    this.player.setVolume(this.level * 100);
    if (this.silent) this.player.mute();
    else this.player.unMute();
  }

  drawToggle() {
    if (this.toggle) this.toggle.textContent = this.wanted ? '⏸ Зупинити звук' : '▶ Увімкнути звук';
  }

  follow() {
    if (this.removed) return;
    const { holder, box } = this;
    const place = box.getBoundingClientRect();
    const visible = this.shown && !this.audio && !this.blocked && !this.failed && box.isConnected && place.width > 0
      && !box.closest('.is-hidden-media');
    holder.classList.toggle('is-visible', visible);
    if (visible) {
      const parent = holder.parentElement.getBoundingClientRect();
      holder.style.cssText = `left:${place.left - parent.left}px;top:${place.top - parent.top}px;`
        + `width:${place.width}px;height:${place.height}px`;
    }
    requestAnimationFrame(() => this.follow());
  }

  remove() {
    this.removed = true;
    clearInterval(this.watch);
    clearTimeout(this.timer);
    this.holder.remove();
  }
}
