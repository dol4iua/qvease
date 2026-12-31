import { joinPage } from './join.js';
import { api, formatDelta, formatScore, h, messagePage, root, storageGet, storageSet } from './util.js';
import { YoutubeMedia, isYoutube } from './youtube.js';

const SPEEDS = [5, 10, 15, 20, 30, 40, 60, 100];
const MEDIA_DRIFT_SECONDS = 1.5;
// Питання, що грають самі за годинником сервера
const PLAYING_KINDS = ['video', 'audio'];
const HIDE_CODE_KEY = 'hideRoomCode';
const VOLUME_KEY = 'mediaVolume';
const MUTED_KEY = 'mediaMuted';
const SOUNDS_OFF_KEY = 'gameSoundsOff';
const CHIME_VOLUME = 0.05;
const HIDDEN_CODE = '••••••';

const formatMultiplier = (value) => String(value).replace('.', ',');

// Годинник браузера, який не стрибає, коли людина чи система переводить час
function clientNow() {
  return (performance.timeOrigin + performance.now()) / 1000;
}
const ANSWER_SECONDS = [0, 10, 15, 20, 30, 45, 60, 90, 120];
const TIMER_TICK_MS = 200;
// Стільки ж сервер приймає натискання тих, хто спізнився
const LATE_PRESS_MS = 2000;
const TIMER_LOW_SECONDS = 5;

export function gamePage(code, role) {
  // Ведучого сервер упізнає за входом на сайт, гравця — за токеном, виданим при вході в кімнату
  const token = role === 'player' ? storageGet(`player:${code}`) : null;
  if (role === 'player' && !token) {
    joinPage(code);
    return;
  }
  new Game(code, role, token).start();
}

// Значок у кутку комірки: усі бачать, що на них чекає файл, а не текст. Текстове питання без значка
const CELL_ICONS = {
  image: ['картинка', '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="8.5" cy="9.5" r="1.5"/><path d="m4 18 5-5 3 3 4-5 5 6"/>'],
  video: ['відео', '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="m10 8.5 5.5 3.5-5.5 3.5z"/>'],
  audio: ['музика або звук', '<path d="M9 18V5l11-2v13"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="17.5" cy="16" r="2.5"/>'],
};

const cellIcon = (kind) => {
  if (!CELL_ICONS[kind]) return null;
  const [name, shapes] = CELL_ICONS[kind];
  const el = h('span', { class: 'cell-kind', role: 'img', 'aria-label': name, title: name });
  el.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true">${shapes}</svg>`;
  return el;
};

const HISTORY_RESULTS = {
  correct: 'Правильно', wrong: 'Неправильно', pass: 'Без оцінки',
  manual: 'Бали змінив ведучий', finalCorrect: 'Правильно', finalWrong: 'Неправильно',
};
const KIND_NAMES = { image: 'Питання з картинкою', video: 'Відеопитання', audio: 'Музичне питання', text: '' };

const mediaWord = (kind) => (kind === 'audio' ? 'музику' : 'відео');

// На iPhone гучність міняють лише кнопки телефона, тож повзунок там нічого не робив би
const canSetVolume = () => {
  const probe = new Audio();
  probe.volume = 0.5;
  return probe.volume === 0.5;
};

const formatTime = (seconds) => {
  const whole = Math.floor(Number.isFinite(seconds) ? seconds : 0);
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, '0')}`;
};

class Game {
  constructor(code, role, token) {
    this.code = code;
    // Вибір запамʼятовується в браузері, щоб код не зʼявився на стрімі після оновлення сторінки
    this.codeHidden = storageGet(HIDE_CODE_KEY) === '1';
    this.soundsOff = storageGet(SOUNDS_OFF_KEY) === '1';
    this.role = role;
    this.token = token;
    this.state = null;
    this.error = '';
    this.prevPhase = null;
    this.audio = null;
    // Відео або звук питання, що грають за годинником сервера
    this.playback = null;
    this.answerMedia = null;
    // Гучність кожен налаштовує лише собі, браузер памʼятає її між іграми
    this.volume = Number(storageGet(VOLUME_KEY) ?? 1);
    this.muted = storageGet(MUTED_KEY) === '1';
    this.textShown = null;
    this.timerEl = null;
    this.timerAt = 0;
    this.timerExpired = false;
    this.readyAt = null;
    this.chatSeen = new Set();
    // Про яке питання браузер уже сказав серверу, що файл завантажено
    this.loadReported = null;
    // Поле ставки чи відповіді супер гри живе між оновленнями, щоб не губився набраний текст
    this.finalForm = null;
    // Назва категорії теж живе між оновленнями: інакше її поява програвалася б знову від кожної події гри
    this.introCard = null;

    this.topbarMount = h('div', { class: 'game-top' });
    this.stageMount = h('div', { class: 'stage-screen' });
    this.youtubeLayer = h('div', { class: 'youtube-layer' });
    // Окремо від сцени: вона перемальовується щоразу, і повзунок вислизав би з-під пальця
    this.mediaMount = h('div', { class: 'game-media' });
    this.actionMount = h('div', { class: 'game-actions' });
    this.scoresMount = h('div', { class: 'game-scores' });
    this.chatList = h('div', { class: 'chat-list', 'aria-live': 'polite' });
    this.chatInput = h('input', { maxlength: 300, placeholder: 'Напиши відповідь або повідомлення', 'aria-label': 'Повідомлення' });

    if (role === 'player') {
      document.addEventListener('keydown', (event) => {
        // Пробіл у полі чату чи відповіді супер гри — це просто пробіл
        if (event.target.matches('input:not([type=range]), textarea')) return;
        if (event.code === 'Space' && !event.repeat && (this.canBuzz() || this.canPressLate())) {
          event.preventDefault();
          this.buzz();
        }
      });
    } else {
      document.addEventListener('keydown', (event) => {
        const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
        if (!step || event.repeat || !this.introActive() || event.target.matches('input, textarea, select')) return;
        event.preventDefault();
        this.stepIntro(step);
      });
    }
  }

  start() {
    root.replaceChildren(
      h('div', { class: `game ${this.role}` },
        this.topbarMount,
        h('div', { class: 'game-body' },
          h('div', { class: 'game-main' }, h('div', { class: 'stage' }, this.stageMount, this.youtubeLayer), this.mediaMount, this.actionMount),
          h('aside', { class: 'chat' },
            this.chatList,
            h('form', { class: 'chat-form', onSubmit: (event) => this.sendChat(event) },
              this.chatInput,
              h('button', { class: 'btn', type: 'submit' }, 'Надіслати'),
            ),
          ),
        ),
        this.scoresMount,
      ),
    );

    const query = this.token ? `?token=${encodeURIComponent(this.token)}` : '';
    const source = new EventSource(`/api/rooms/${this.code}/events${query}`);
    source.onmessage = (event) => {
      this.state = JSON.parse(event.data);
      if (!this.state.current?.mustLoad && !this.state.final?.mustLoad) this.loadReported = null;
      this.timerAt = performance.now();
      this.timerExpired = this.timerValue() === 0;
      this.syncReady();
      this.playBuzzSound();
      this.render();
    };
    source.addEventListener('reveal', (event) => this.onReveal(JSON.parse(event.data)));
    source.addEventListener('chat', (event) => this.onChat(JSON.parse(event.data)));
    source.addEventListener('latency', (event) => this.onLatency(JSON.parse(event.data)));
    setInterval(() => this.tickTimer(), TIMER_TICK_MS);
    source.onerror = () => {
      // CLOSED означає відмову сервера (кімнати більше немає або гравця видалено), інакше браузер перепідключиться сам
      if (source.readyState === EventSource.CLOSED) {
        messagePage('Гру завершено', 'Кімнати більше немає, або ведучий прибрав тебе з гри.');
      }
    };
  }

  timerValue() {
    const cur = this.state?.current ?? this.state?.final;
    if (cur?.timerLeft == null) return null;
    if (cur.timerStartsIn === null) return cur.timerLeft;
    const elapsed = (performance.now() - this.timerAt) / 1000 - cur.timerStartsIn;
    return Math.max(0, cur.timerLeft - Math.max(0, elapsed));
  }

  tickTimer() {
    this.updateTimerEl();
    this.updateMediaBar();
    this.sendFinalDraft();
    const expired = this.timerValue() === 0;
    if (expired === this.timerExpired) return;
    this.timerExpired = expired;
    // Перемальовується лише панель кнопок: питання й відео лишаються на місці
    this.setChildren(this.actionMount, [this.renderActionBar()].filter(Boolean));
  }

  // Той самий вузол не вставляється заново: інакше поле введення втратило б фокус
  setChildren(mount, nodes) {
    const same = nodes.length === mount.childNodes.length && nodes.every((node, i) => mount.childNodes[i] === node);
    if (!same) mount.replaceChildren(...nodes);
  }

  // Набране, але не надіслане перед кінцем часу теж зараховується, щоб гравець не втратив ставку чи відповідь
  sendFinalDraft() {
    const f = this.state?.final;
    const form = this.finalForm;
    if (!f || !form || form.autoSent || !f.isPlayer || this.timerValue() === null || this.timerValue() > 1) return;
    const value = form.input.value.trim();
    if (!value) return;
    if (f.phase === 'bets' && f.myBet === null) {
      form.autoSent = true;
      this.sendBet(Number(value));
    } else if (f.phase === 'question' && value !== f.myAnswer) {
      form.autoSent = true;
      this.sendAnswer(value);
    }
  }

  updateTimerEl() {
    if (!this.timerEl) return;
    const value = this.timerValue();
    const paused = this.state.current?.paused;
    this.timerEl.hidden = value === null && !paused;
    let label = '';
    if (paused) label = value === null ? 'Пауза' : `Пауза · ${Math.ceil(value)} с`;
    else if (value === 0) label = 'Час вийшов';
    else if (value !== null) label = `${Math.ceil(value)} с`;
    if (this.timerEl.textContent !== label) this.timerEl.textContent = label;
    this.timerEl.classList.toggle('is-low', value !== null && value <= TIMER_LOW_SECONDS);
    this.timerEl.classList.toggle('is-paused', Boolean(paused));
  }

  playBuzzSound() {
    const phase = this.state.current?.phase ?? null;
    if (phase === 'buzzed' && this.prevPhase !== 'buzzed') {
      this.buzzedAt = performance.now();
      this.chime();
      if (this.state.current.buzzer === this.state.me) this.chatInput.focus();
    }
    this.prevPhase = phase;
  }

  // Дві тихі низькі ноти, що плавно зʼявляються й згасають: різкий початок і кінець чутно як неприємне клацання
  chime() {
    if (this.soundsOff) return;
    try {
      this.audio ??= new AudioContext();
      [392, 523].forEach((frequency, index) => {
        const start = this.audio.currentTime + index * 0.12;
        const osc = this.audio.createOscillator();
        const gain = this.audio.createGain();
        osc.frequency.value = frequency;
        gain.gain.setValueAtTime(0, start);
        gain.gain.linearRampToValueAtTime(CHIME_VOLUME, start + 0.03);
        gain.gain.exponentialRampToValueAtTime(0.0001, start + 0.4);
        osc.connect(gain).connect(this.audio.destination);
        osc.start(start);
        osc.stop(start + 0.42);
      });
    } catch {
      // Звук необовʼязковий.
    }
  }

  async send(action) {
    this.error = '';
    try {
      await api(`/api/rooms/${this.code}/host-action`, { method: 'POST', body: action });
    } catch (err) {
      this.error = err.message;
      this.render();
    }
  }

  playerName(id) {
    return this.state.players.find((p) => p.id === id)?.name ?? '';
  }

  canBuzz() {
    const cur = this.state?.current;
    return Boolean(
      cur && cur.phase === 'open' && !cur.pressed && !cur.paused && !cur.loading && !cur.waiting
        && this.timerValue() !== 0
        && !cur.lockedOut.includes(this.state.me) && (!cur.gift || cur.gift.to === this.state.me),
    );
  }

  // Відповідає вже інший, але натискання ще рахується, щоб показати, скільки забракло
  canPressLate() {
    const cur = this.state?.current;
    return Boolean(cur && cur.phase === 'buzzed' && !cur.gift && !cur.lockedOut.includes(this.state.me)
      && cur.race.every((entry) => entry.id !== this.state.me) && performance.now() - this.buzzedAt < LATE_PRESS_MS);
  }

  // Звідки рахувати реакцію: питання вже повністю видно й кнопка відкрита. Для відео чіткого старту немає
  syncReady() {
    const cur = this.state?.current;
    const ready = cur && cur.phase === 'open' && !cur.paused && !cur.loading && !PLAYING_KINDS.includes(cur.kind)
      && !cur.textMask;
    if (!ready) this.readyAt = null;
    else this.readyAt ??= performance.now();
  }

  async buzz() {
    if (!this.canBuzz() && !this.canPressLate()) return;
    this.error = '';
    const pressedAt = clientNow();
    const reactionMs = this.readyAt === null ? null : performance.now() - this.readyAt;
    try {
      await api(`/api/rooms/${this.code}/buzz`, { method: 'POST', body: { token: this.token, pressedAt, reactionMs } });
    } catch (err) {
      this.error = err.message;
      this.render();
    }
  }

  // Сервер чекає, поки файл питання завантажать усі. Помилка завантаження теж рахується, щоб не тримати гру
  watchLoad(el, view) {
    if (!view.mustLoad || this.loadReported === view.loadKey) return;
    const done = () => this.reportLoaded(view.loadKey);
    const ready = el.tagName === 'IMG' ? el.complete && el.naturalWidth > 0 : el.readyState >= 4;
    if (ready) {
      done();
      return;
    }
    el.addEventListener(el.tagName === 'IMG' ? 'load' : 'canplaythrough', done, { once: true });
    el.addEventListener('error', done, { once: true });
  }

  reportLoaded(key) {
    if (this.loadReported === key) return;
    this.loadReported = key;
    api(`/api/rooms/${this.code}/loaded`, { method: 'POST', body: { token: this.token, key } })
      .catch(() => { this.loadReported = null; });
  }

  async sendFinal(path, body) {
    this.error = '';
    try {
      await api(`/api/rooms/${this.code}/${path}`, { method: 'POST', body: { token: this.token, ...body } });
    } catch (err) {
      this.error = err.message;
      this.render();
    }
  }

  sendBet(bet) {
    return this.sendFinal('final-bet', { bet });
  }

  sendAnswer(answer) {
    return this.sendFinal('final-answer', { answer });
  }

  async sendChat(event) {
    event.preventDefault();
    const text = this.chatInput.value.trim();
    if (!text) return;
    this.chatInput.value = '';
    try {
      if (this.role === 'host') {
        await api(`/api/rooms/${this.code}/host-action`, { method: 'POST', body: { type: 'chat', text } });
      } else {
        await api(`/api/rooms/${this.code}/chat`, { method: 'POST', body: { token: this.token, text } });
      }
    } catch (err) {
      this.chatInput.value = text;
      this.error = err.message;
      this.render();
    }
  }

  onLatency({ nonce }) {
    // Відповідь іде одразу: сервер за нею вимірює пінг гравця. Втрачений замір не страшний
    const body = { token: this.token, nonce, clientTime: clientNow() };
    api(`/api/rooms/${this.code}/pong`, { method: 'POST', body }).catch(() => {});
  }

  onChat(messages) {
    const atBottom = this.chatList.scrollHeight - this.chatList.scrollTop - this.chatList.clientHeight < 40;
    for (const message of messages) {
      // Після перепідключення сервер надсилає історію чату ще раз
      if (this.chatSeen.has(message.id)) continue;
      this.chatSeen.add(message.id);
      if (message.role === 'score') {
        this.chatList.append(this.renderHistoryLine(message));
        continue;
      }
      if (message.role === 'buzz') {
        this.chatList.append(this.renderBuzzLog(message));
        continue;
      }
      const classes = ['chat-message'];
      if (message.isAnswer) classes.push('is-answer');
      if (message.role === 'host') classes.push('is-host');
      this.chatList.append(
        h('div', { class: classes.join(' ') },
          h('span', { class: 'chat-name' }, `${message.name}: `),
          message.text,
        ),
      );
    }
    if (atBottom) this.chatList.scrollTop = this.chatList.scrollHeight;
  }

  renderHistoryLine(message) {
    const time = new Date(message.time * 1000).toLocaleTimeString('uk-UA');
    return h('div', { class: `chat-history ${message.delta < 0 ? 'is-minus' : 'is-plus'}` },
      h('span', { class: 'chat-history-time' }, time),
      h('span', { class: 'chat-history-name' }, message.name),
      h('strong', {}, formatDelta(message.delta)),
      h('span', { class: 'chat-history-note' }, message.text),
    );
  }

  renderBuzzLog(message) {
    const time = new Date(message.time * 1000).toLocaleTimeString('uk-UA');
    return h('div', { class: 'chat-buzz' },
      h('div', { class: 'chat-history-time' }, `${time} · натискання`),
      message.presses.map(({ name, gapMs, pingMs, travelMs, reactionMs }, index) => h('div', { class: 'chat-buzz-line' },
        h('span', { class: 'chat-history-name' }, name),
        h('span', {}, index === 0 ? 'перший' : `+${gapMs} мс`),
        h('span', { class: 'chat-history-time chat-buzz-details' }, [
          pingMs === null ? 'пінг невідомий' : `пінг ${pingMs} мс`,
          travelMs === null ? null : `дійшло за ${travelMs} мс`,
          reactionMs === null ? null : `реакція ${reactionMs} мс`,
        ].filter(Boolean).join(' · ')),
      )),
    );
  }

  onReveal({ start, text }) {
    // Сервер рахує символи, а не UTF-16: емодзі в тексті не мають зупиняти показ
    if (!this.textShown || start !== [...this.textShown.textContent].length) return;
    this.textShown.append(h('span', { class: 'text-new' }, text));
    this.textHidden.textContent = this.textHidden.textContent.slice([...text].length);
    // Стан теж оновлюється, бо панель кнопок і повторний показ беруть текст звідти
    const cur = this.state.current;
    cur.text += text;
    cur.textMask = this.textHidden.textContent;
    this.syncReady();
  }

  render() {
    this.topbarMount.replaceChildren(this.renderTopbar());
    this.setChildren(this.stageMount, [this.renderStage()]);
    this.setChildren(this.mediaMount, this.playback ? [this.playback.bar] : []);
    this.updateMediaBar();
    this.setChildren(this.actionMount, [this.renderActionBar()].filter(Boolean));
    this.scoresMount.replaceChildren(this.renderScores());
    this.updateTimerEl();
  }

  // Лише сигнал гри. Гучність музики й відео налаштовується окремо, під питанням
  renderSoundToggle() {
    const label = this.soundsOff ? 'Увімкнути сигнал гри' : 'Вимкнути сигнал гри';
    return h('button', {
      class: 'btn btn-small btn-ghost sound-toggle',
      'aria-label': label,
      title: label,
      onClick: () => {
        this.soundsOff = !this.soundsOff;
        storageSet(SOUNDS_OFF_KEY, this.soundsOff ? '1' : '0');
        this.chime();
        this.topbarMount.replaceChildren(this.renderTopbar());
        this.topbarMount.querySelector('.sound-toggle').focus();
      },
    }, this.soundsOff ? '🔕' : '🔔');
  }

  renderTopbar() {
    const s = this.state;
    const round = s.rounds[s.roundIndex];
    return h('header', { class: 'topbar' },
      h('div', { class: 'topbar-title' }, s.rounds.length > 1 ? `${s.title} · ${round.name}` : s.title),
      this.error ? h('span', { class: 'error', role: 'alert' }, this.error) : null,
      h('div', { class: 'topbar-code', title: 'Код кімнати' }, this.codeHidden ? HIDDEN_CODE : s.code),
      h('button', {
        class: 'link-button',
        'aria-label': this.codeHidden ? 'Показати код кімнати' : 'Приховати код кімнати',
        onClick: () => {
          this.codeHidden = !this.codeHidden;
          storageSet(HIDE_CODE_KEY, this.codeHidden ? '1' : '0');
          this.topbarMount.replaceChildren(this.renderTopbar());
        },
      }, this.codeHidden ? 'Показати' : 'Приховати'),
      h('div', { class: 'muted' }, `${s.players.length}/${s.maxPlayers}`),
      this.renderSoundToggle(),
      s.multiplier !== 1 && s.role !== 'host'
        ? h('div', { class: 'points-badge', title: 'Ведучий змінив бали питань' }, `Бали ×${formatMultiplier(s.multiplier)}`)
        : null,
      s.role === 'host'
        ? h('div', { class: 'topbar-actions' },
            h('label', { class: 'speed-control' }, 'Текст:', this.renderSpeedSelect()),
            h('label', { class: 'speed-control' }, 'Час:', this.renderTimerSelect()),
            h('button', {
              class: `btn btn-small${s.multiplier !== 1 ? ' btn-primary' : ''}`,
              onClick: () => this.pointsDialog(),
            }, s.multiplier !== 1 ? `Бали ×${formatMultiplier(s.multiplier)}` : 'Бали ×'),
            h('button', { class: 'btn btn-small', onClick: () => this.inviteDialog() }, 'Запросити'),
            s.finished
              ? null
              : h('button', {
                  class: 'btn btn-small btn-ghost',
                  onClick: () => {
                    if (confirm('Завершити гру й показати результати?')) this.send({ type: 'finish' });
                  },
                }, 'Завершити'),
          )
        : null,
    );
  }

  renderSpeedSelect() {
    const speed = this.state.speed;
    const options = [...new Set([...SPEEDS, speed])].sort((a, b) => a - b);
    return h('select', {
      'aria-label': 'Швидкість тексту, символів за секунду',
      onChange: (event) => this.send({ type: 'setSpeed', speed: Number(event.target.value) }),
    }, options.map((value) => h('option', { value, selected: value === speed }, `${value} симв/с`)));
  }

  renderTimerSelect() {
    const seconds = this.state.answerSeconds;
    const options = [...new Set([...ANSWER_SECONDS, seconds])].sort((a, b) => a - b);
    return h('select', {
      'aria-label': 'Час на відповідь, секунд',
      onChange: (event) => this.send({ type: 'setAnswerSeconds', seconds: Number(event.target.value) }),
    }, options.map((value) => h('option', { value, selected: value === seconds }, value ? `${value} с` : 'без таймера')));
  }

  renderStage() {
    const s = this.state;
    if (s.finished) return this.renderFinish();
    if (s.final) return this.renderFinal();
    this.finalForm = null;
    if (s.current) return this.renderQuestion();
    this.textShown = null;
    this.stopPlayback();
    this.stopAnswerMedia();
    if (this.introActive()) return this.renderIntro();
    this.introCard = null;
    return this.renderBoard();
  }

  introActive() {
    const s = this.state;
    return Boolean(s && s.intro !== null && !s.current && !s.final && !s.finished);
  }

  renderIntro() {
    const s = this.state;
    const key = `${s.roundIndex}-${s.intro}`;
    if (this.introCard?.key !== key) {
      const el = h('div', { class: 'intro' },
        h('p', { class: 'intro-count' }, `${s.rounds.length > 1 ? `${s.rounds[s.roundIndex].name} · ` : ''}Категорія ${s.intro + 1} з ${s.themes.length}`),
        h('h2', { class: 'intro-name' }, s.themes[s.intro].name || 'Без назви'),
      );
      this.introCard = { key, el };
    }
    return this.introCard.el;
  }

  // Після останньої категорії гортання вперед повертає табло
  stepIntro(step) {
    const index = this.state.intro + step;
    if (index < 0) return;
    this.send({ type: 'intro', index: index < this.state.themes.length ? index : null });
  }

  renderIntroControls() {
    const s = this.state;
    const isLast = s.intro === s.themes.length - 1;
    return h('div', { class: 'controls' },
      h('button', { class: 'btn', disabled: s.intro === 0, onClick: () => this.stepIntro(-1) }, '← Назад'),
      h('button', { class: 'btn btn-primary', onClick: () => this.stepIntro(1) }, isLast ? 'До табло' : 'Далі →'),
      isLast ? null : h('button', { class: 'btn btn-ghost', onClick: () => this.send({ type: 'intro', index: null }) }, 'Пропустити'),
    );
  }

  renderBoard() {
    const s = this.state;
    const cols = Math.max(...s.themes.map((theme) => theme.cells.length));
    const isHost = s.role === 'host';
    const cells = [];
    s.themes.forEach((theme, t) => {
      cells.push(h('div', { class: 'theme-name' }, theme.name));
      for (let q = 0; q < cols; q++) {
        const cell = theme.cells[q];
        if (!cell) {
          cells.push(h('div', { class: 'cell is-empty' }));
          continue;
        }
        const label = formatScore(cell.points);
        const props = { class: `cell${cell.used ? ' is-used' : ''}${cell.gift ? ' is-gift' : ''}` };
        if (isHost) {
          props['aria-label'] = `${theme.name}: ${label}${CELL_ICONS[cell.kind] ? `, ${CELL_ICONS[cell.kind][0]}` : ''}`
            + `${cell.gift ? ', дарунок' : ''}${cell.used ? ', уже зіграно' : ''}`;
          props.onClick = () => {
            if (cell.used && !confirm('Це питання вже зіграно. Відкрити його ще раз?')) return;
            this.send({ type: 'open', t, q });
          };
          cells.push(h('button', props, label, cellIcon(cell.kind)));
        } else {
          cells.push(h('div', props, label, cellIcon(cell.kind)));
        }
      }
    });
    return h('div', { class: 'board', style: `--cols:${cols};--rows:${s.themes.length}` }, cells);
  }

  // Картинка, відео чи звук питання. Поки інші ще завантажують файл, гравець бачить лише напис
  renderQuestionMedia(view) {
    let el = null;
    if (view.kind === 'image') el = h('img', { class: 'question-image', src: view.media, alt: 'Картинка до питання' });
    else if (PLAYING_KINDS.includes(view.kind)) el = this.renderPlayback(view);
    if (!el) return [];
    this.watchLoad(el.tagName === 'DIV' ? this.playback.el : el, view);
    const hidden = (view.loading || view.waiting) && this.state.role !== 'host';
    return [
      hidden
        ? h('div', { class: 'loading-note', role: 'status' }, view.waiting
          ? `Приготуйся: ведучий зараз запустить ${mediaWord(view.kind)}`
          : 'Завантаження… чекаємо всіх гравців')
        : null,
      hidden ? h('div', { class: 'is-hidden-media' }, el) : el,
    ];
  }

  renderQuestion() {
    const cur = this.state.current;
    const gift = cur.gift;
    // Поки дарунок не віддано, гравці питання не бачать, а ведучий бачить його під карткою
    const hidden = gift && gift.stage !== 'play' && this.state.role !== 'host';
    if (hidden) {
      this.textShown = null;
      this.stopPlayback();
    }
    return h('div', { class: `question${gift ? ' is-gift' : ''}` },
      h('div', { class: 'question-head' },
        h('span', {}, gift ? `🎁 ${cur.theme}` : cur.theme),
        this.timerEl = h('span', { class: 'question-timer', role: 'timer' }),
        h('span', {}, formatScore(gift?.stake ?? cur.points)),
      ),
      h('div', { class: 'question-body' },
        gift ? this.renderGiftCard(gift) : null,
        ...(hidden ? [] : this.renderQuestionMedia(cur)),
        hidden ? null : this.renderQuestionText(cur),
        cur.last
          ? h('div', { class: 'last-result' }, `${cur.last.name}: ${formatDelta(cur.last.delta)}`)
          : null,
        cur.answer !== undefined
          ? h('div', { class: 'answer' },
              cur.phase === 'revealed' ? null : h('small', {}, 'Відповідь бачиш тільки ти'),
              cur.answer || (cur.answerMedia ? null : '—'),
              this.renderAnswerMedia(cur),
            )
          : null,
      ),
    );
  }

  renderGiftCard(gift) {
    const s = this.state;
    let note;
    if (gift.stage === 'choose') {
      note = gift.from
        ? `Питання дарує ${gift.fromName}: за останню правильну відповідь`
        : 'Кому дістанеться питання, вирішує ведучий';
    } else if (gift.stage === 'bet') {
      note = `${gift.toName} обирає ціну: ${formatScore(gift.points)} або ×2 — ${formatScore(gift.points * 2)}`;
    } else {
      note = `Відповідає ${gift.toName}: ${formatDelta(gift.stake)} за правильну відповідь, ${formatDelta(-gift.stake)} за помилку`;
    }
    return h('div', { class: 'gift-card' },
      h('div', { class: 'gift-title' }, '🎁 Питання-дарунок'),
      h('p', { class: 'final-note' }, note),
      s.role === 'host' && gift.stage !== 'play' ? h('p', { class: 'final-note' }, 'Питання нижче бачиш лише ти.') : null,
    );
  }

  // Хто дарує й хто обирає ціну. Ведучий може зробити будь-який крок за гравця
  renderGiftActions(gift, asHost) {
    const s = this.state;
    const act = (type, body) => (asHost ? this.send({ type, ...body }) : this.sendFinal(type === 'giftChoose'
      ? 'gift-choose' : 'gift-bet', body));
    if (gift.stage === 'choose') {
      const others = s.players.filter((p) => asHost || p.id !== s.me);
      const targets = others.length ? others : s.players;
      return [
        h('div', { class: 'controls-status' }, asHost
          ? (gift.from ? `Дарує ${gift.fromName}. Можеш обрати замість гравця:` : 'Обери, кому подарувати питання:')
          : 'Кому подаруєш питання?'),
        ...targets.map((p) => h('button', { class: 'btn', onClick: () => act('giftChoose', { playerId: p.id }) }, p.name)),
      ];
    }
    return [
      h('div', { class: 'controls-status' }, asHost ? `${gift.toName} обирає ціну. Можеш обрати замість гравця:` : 'Тобі подарували питання. За скільки відповідаєш?'),
      h('button', { class: 'btn btn-primary', onClick: () => act('giftBet', { double: false }) },
        `Номінал ${formatScore(gift.points)}`),
      h('button', { class: 'btn btn-primary', onClick: () => act('giftBet', { double: true }) },
        `×2 — ${formatScore(gift.points * 2)}`),
    ];
  }

  renderQuestionText(cur) {
    if (cur.kind !== 'text') {
      this.textShown = null;
      return cur.text ? h('div', { class: 'question-text' }, cur.text) : null;
    }
    this.textShown = h('span', {}, cur.text);
    this.textHidden = h('span', { class: 'text-hidden', 'aria-hidden': 'true' }, cur.textMask);
    return h('div', { class: 'question-text is-typed' }, this.textShown, this.textHidden);
  }

  renderAnswerMedia(cur) {
    if (!cur.answerMedia) {
      this.stopAnswerMedia();
      return null;
    }
    // Той самий елемент зберігається між оновленнями, інакше відео відповіді починалося б спочатку
    if (this.answerMedia?.url !== cur.answerMedia) {
      this.stopAnswerMedia();
      const el = {
        video: () => h('video', {
          class: 'answer-media', src: cur.answerMedia, controls: true, playsinline: true, preload: 'metadata',
        }),
        audio: () => h('audio', { class: 'answer-audio', src: cur.answerMedia, controls: true, preload: 'metadata' }),
        image: () => h('img', { class: 'answer-media', src: cur.answerMedia, alt: 'Картинка до відповіді' }),
        youtube: () => new YoutubeMedia(cur.answerMedia, this.youtubeLayer, {
          controls: true, audio: cur.answerMedia.endsWith('&audio=1'),
        }),
      }[cur.answerMediaKind]();
      this.applyVolume(el);
      this.answerMedia = { url: cur.answerMedia, el };
    }
    return this.answerMedia.el.box ?? this.answerMedia.el;
  }

  stopAnswerMedia() {
    if (this.answerMedia?.el.pause) this.answerMedia.el.pause();
    this.answerMedia?.el.remove();
    this.answerMedia = null;
  }

  renderPlayback(cur) {
    // Той самий елемент зберігається між оновленнями, інакше відео чи звук починалися б спочатку
    if (!this.playback || this.playback.url !== cur.media) {
      this.stopPlayback();
      const isAudio = cur.kind === 'audio';
      // Звук без елементів керування: перемотувати й ставити на паузу його може лише ведучий через гру
      const el = isYoutube(cur.media) ? new YoutubeMedia(cur.media, this.youtubeLayer, { audio: isAudio }) : isAudio
        ? h('audio', { src: cur.media, preload: 'auto' })
        : h('video', { class: 'question-image', src: cur.media, playsinline: true, preload: 'auto' });
      const unblock = h('button', {
        class: 'btn btn-primary video-unblock',
        hidden: true,
        onClick: () => {
          unblock.hidden = true;
          this.syncPlayback();
        },
      }, isAudio ? '▶ Увімкнути звук' : '▶ Увімкнути відео');
      const wrap = isAudio
        ? h('div', { class: 'video-wrap audio-wrap' }, h('div', { class: 'audio-note', 'aria-hidden': 'true' }, '♪'), el.box ?? el,
          unblock)
        : h('div', { class: 'video-wrap' }, el.box ?? el, unblock);
      this.applyVolume(el);
      // Після перемотування в когось файл довантажується довше. Наздоганяємо решту, але лише раз,
      // щоб на повільному інтернеті стрибки не йшли по колу
      el.addEventListener('playing', () => {
        unblock.hidden = true;
        if (this.playback?.el !== el || this.playback.corrected) return;
        this.playback.corrected = true;
        this.alignPlayback(false);
      });
      this.playback = { url: cur.media, el, unblock, wrap, seeks: null, corrected: false };
      Object.assign(this.playback, this.createMediaBar(cur.kind));
    }
    this.syncPlayback();
    return this.playback.wrap;
  }

  mediaView() {
    return this.state.current ?? this.state.final;
  }

  // Де файл має бути цієї миті за годинником сервера
  mediaPosition() {
    const cur = this.mediaView();
    return cur.mediaTime + (cur.playing ? (performance.now() - this.timerAt) / 1000 : 0);
  }

  mediaEnded() {
    // Годинник гри може піти далі кінця ролика, а play() на завершеному відео запустив би його спочатку
    return this.playback.el.duration <= this.mediaPosition();
  }

  alignPlayback(force) {
    const { el } = this.playback;
    const target = this.mediaEnded() ? el.duration : this.mediaPosition();
    if (force || Math.abs(el.currentTime - target) > MEDIA_DRIFT_SECONDS) el.currentTime = target;
  }

  syncPlayback() {
    const cur = this.mediaView();
    const { el, unblock } = this.playback;
    this.alignPlayback(this.playback.seeks !== cur.mediaSeeks);
    this.playback.seeks = cur.mediaSeeks;
    this.playback.corrected = false;
    if (cur.playing && !this.mediaEnded()) {
      // Браузер може заборонити автозапуск зі звуком, поки людина нічого не натиснула.
      // Перерваний паузою запуск теж дає помилку, але дозволу людини він не потребує
      el.play().then(() => { unblock.hidden = true; }, (err) => {
        if (err.name === 'NotAllowedError') unblock.hidden = false;
      });
    } else {
      el.pause();
    }
  }

  applyVolume(el) {
    el.volume = this.volume;
    el.muted = this.muted;
  }

  setVolume(volume, muted) {
    this.volume = volume;
    this.muted = muted;
    storageSet(VOLUME_KEY, String(volume));
    storageSet(MUTED_KEY, muted ? '1' : '0');
    for (const media of [this.playback, this.answerMedia]) {
      if (media?.el.play) this.applyVolume(media.el);
    }
    this.updateMediaBar();
  }

  // Панель під питанням: гучність у кожного своя, а відтворенням і перемотуванням для всіх керує ведучий
  createMediaBar(kind) {
    const mute = h('button', { class: 'btn btn-small media-mute', onClick: () => {
      this.setVolume(this.volume || 1, this.volume > 0 && !this.muted);
    } });
    const volume = h('input', {
      type: 'range', min: 0, max: 100, step: 5, value: 100, class: 'media-volume', 'aria-label': 'Гучність лише для тебе',
      hidden: !canSetVolume(),
      onInput: (event) => this.setVolume(event.target.value / 100, false),
    });
    if (this.role !== 'host') {
      return { mute, volume, bar: h('div', { class: 'media-bar' }, mute, volume) };
    }
    const play = h('button', { class: 'btn btn-small media-play', onClick: () => this.toggleMedia() });
    const time = h('span', { class: 'media-time' });
    const seek = h('input', {
      type: 'range', min: 0, max: 0, step: 0.5, value: 0, class: 'media-seek',
      'aria-label': `Перемотати ${mediaWord(kind)} для всіх`,
      onInput: () => {
        this.playback.dragging = true;
        this.updateMediaBar();
      },
      onChange: async () => {
        await this.send({ type: 'mediaSeek', time: Number(seek.value) });
        if (this.playback) this.playback.dragging = false;
      },
    });
    return { mute, volume, play, time, seek, bar: h('div', { class: 'media-bar' }, play, seek, time, mute, volume) };
  }

  async toggleMedia() {
    const { playing } = this.mediaView();
    if (!this.mediaEnded()) {
      this.send({ type: 'mediaPlay', playing: !playing });
      return;
    }
    await this.send({ type: 'mediaSeek', time: 0 });
    if (!playing) this.send({ type: 'mediaPlay', playing: true });
  }

  updateMediaBar() {
    if (!this.playback) return;
    const { el, mute, volume, play, time, seek, dragging } = this.playback;
    const silent = this.muted || this.volume === 0;
    mute.textContent = silent ? '🔇' : '🔊';
    mute.setAttribute('aria-label', silent ? 'Увімкнути звук' : 'Вимкнути звук');
    mute.title = silent ? 'Увімкнути звук' : 'Вимкнути звук';
    volume.value = silent ? 0 : Math.round(this.volume * 100);
    if (!play) return;
    const cur = this.mediaView();
    const duration = Number.isFinite(el.duration) ? el.duration : 0;
    const running = cur.playing && !this.mediaEnded();
    play.textContent = running ? '⏸' : '▶';
    play.title = running ? 'Зупинити в усіх' : 'Грати в усіх';
    play.setAttribute('aria-label', play.title);
    play.disabled = Boolean(cur.waiting || cur.loading || cur.paused || ['buzzed', 'bets'].includes(cur.phase));
    seek.disabled = !duration || cur.phase === 'bets';
    seek.max = duration;
    if (!dragging) seek.value = Math.min(duration, this.mediaPosition());
    time.textContent = `${formatTime(Number(seek.value))} / ${formatTime(duration)}`;
  }

  // Поки ведучий не запустив файл, гравці бачать заставку
  renderStartControls(view, ...others) {
    return h('div', { class: 'controls' },
      h('div', { class: 'controls-status' }, view.loading
        ? `Гравці бачать заставку. Ще завантажують: ${view.loadingNames.join(', ')}`
        : 'Гравці бачать заставку'),
      h('button', { class: 'btn btn-primary', onClick: () => this.send({ type: 'mediaStart' }) },
        `▶ Запустити ${mediaWord(view.kind)}`),
      ...others,
    );
  }

  stopPlayback() {
    if (this.playback) {
      this.playback.el.pause();
      this.playback.el.remove();
    }
    this.playback = null;
  }

  renderActionBar() {
    const s = this.state;
    if (s.finished) return null;
    if (s.final) return s.role === 'host' ? this.renderFinalHostControls() : this.renderFinalPlayerForm();
    if (s.current) return s.role === 'host' ? this.renderHostControls() : this.renderBuzzer();
    if (s.role !== 'host') return null;
    return this.introActive() ? this.renderIntroControls() : this.renderBoardControls();
  }

  renderBoardControls() {
    const s = this.state;
    const buttons = s.rounds.length > 1
      ? s.rounds.map((round, index) => h('button', {
          class: `btn${index === s.roundIndex ? ' btn-primary' : ''}`,
          onClick: () => this.send({ type: 'round', index }),
        }, `${round.name} (${round.left})`))
      : [];
    buttons.push(h('button', { class: 'btn', onClick: () => this.send({ type: 'intro', index: 0 }) }, 'Представити категорії питань'));
    if (s.hasFinal) {
      const allPlayed = s.rounds.every((round) => round.left === 0);
      buttons.push(h('button', {
        class: `btn ${allPlayed ? 'btn-primary' : 'btn-ghost'}`,
        onClick: () => {
          if (!allPlayed && !confirm('Ще є незіграні питання. Почати супер гру?')) return;
          this.send({ type: 'finalStart' });
        },
      }, '★ Супер гра'));
    }
    return h('div', { class: 'controls' }, buttons);
  }

  renderFinal() {
    const s = this.state;
    const f = s.final;
    const isHost = s.role === 'host';
    this.textShown = null;
    const hasQuestion = f.kind !== undefined;
    if (!hasQuestion || !PLAYING_KINDS.includes(f.kind)) this.stopPlayback();
    const textShown = f.text !== undefined && (isHost || !f.loading);
    const judged = f.participants.filter((p) => p.result !== null && p.result !== undefined);
    const current = f.participants.find((p) => p.id === f.current);
    return h('div', { class: 'question final' },
      h('div', { class: 'question-head' },
        h('span', {}, '★ Супер гра'),
        this.timerEl = h('span', { class: 'question-timer', role: 'timer' }),
        h('span', {}, f.theme),
      ),
      h('div', { class: 'question-body' },
        f.phase === 'bets'
          ? h('div', { class: 'final-theme' },
              h('small', {}, 'Тема супер гри'),
              f.theme || 'Без теми',
              h('p', { class: 'final-note' }, isHost
                ? 'Гравці роблять ставки наосліп. Питання нижче бачиш лише ти.'
                : 'Зроби ставку: скільки своїх балів ризикнеш. Питання зʼявиться, коли поставлять усі.'),
            )
          : null,
        hasQuestion && (f.phase !== 'bets' || isHost) ? this.renderQuestionMedia(f) : null,
        textShown && f.text ? h('div', { class: 'question-text' }, f.text) : null,
        current
          ? h('div', { class: 'final-current' },
              h('small', {}, `Відповідь гравця ${current.name}`),
              current.answer || '(без відповіді)',
            )
          : null,
        this.renderFinalAnswer(f),
        judged.length ? this.renderFinalResults(judged) : null,
        f.phase === 'done' && !f.participants.length
          ? h('p', { class: 'final-note' }, 'У супер грі ніхто не грав: ні в кого не було балів більше нуля.')
          : null,
      ),
    );
  }

  renderFinalAnswer(f) {
    if (f.answer === undefined) {
      this.stopAnswerMedia();
      return null;
    }
    return h('div', { class: 'answer' },
      f.phase === 'done' ? null : h('small', {}, 'Відповідь бачиш тільки ти'),
      f.answer || (f.answerMedia ? null : '—'),
      this.renderAnswerMedia(f),
    );
  }

  renderFinalResults(judged) {
    return h('ul', { class: 'final-results' }, judged.map((p) => h('li', { class: p.result ? 'is-right' : 'is-wrong' },
      h('span', { class: 'final-results-name' }, p.name),
      h('span', { class: 'final-results-answer' }, p.answer || '(без відповіді)'),
      h('strong', {}, formatDelta(p.result ? p.bet : -p.bet)),
    )));
  }

  renderFinalHostControls() {
    const f = this.state.final;
    const total = f.participants.length;
    const cancel = h('button', {
      class: 'btn btn-ghost',
      onClick: () => {
        if (confirm('Скасувати супер гру? Ставки й відповіді зникнуть.')) this.send({ type: 'finalCancel' });
      },
    }, 'Скасувати');
    if (f.phase === 'bets') {
      const done = f.participants.filter((p) => p.hasBet).length;
      return h('div', { class: 'controls' },
        h('div', { class: 'controls-status' }, total ? `Ставки зробили: ${done} з ${total}` : 'Немає гравців з балами'),
        h('button', { class: 'btn', onClick: () => this.send({ type: 'finalNext' }) }, 'Показати питання'),
        cancel,
      );
    }
    if (f.phase === 'question' && f.waiting) return this.renderStartControls(f, cancel);
    if (f.phase === 'question' && f.loading) {
      return h('div', { class: 'controls' },
        h('div', { class: 'controls-status' }, `Чекаємо завантаження: ${f.loadingNames.join(', ')}`),
        h('button', { class: 'btn', onClick: () => this.send({ type: 'startNow' }) }, 'Почати зараз'),
        cancel,
      );
    }
    if (f.phase === 'question') {
      const done = f.participants.filter((p) => p.hasAnswer).length;
      return h('div', { class: 'controls' },
        h('div', { class: 'controls-status' }, `Відповіли: ${done} з ${total}`),
        h('button', { class: 'btn', onClick: () => this.send({ type: 'finalNext' }) }, 'Перевіряти відповіді'),
        cancel,
      );
    }
    if (f.phase === 'judging') {
      const current = f.participants.find((p) => p.id === f.current);
      return h('div', { class: 'controls' },
        h('div', { class: 'controls-status' }, `${current.name}, ставка ${formatScore(current.bet)}`),
        h('button', { class: 'btn btn-good', onClick: () => this.send({ type: 'finalJudge', correct: true }) },
          `Правильно +${current.bet}`),
        h('button', { class: 'btn btn-bad', onClick: () => this.send({ type: 'finalJudge', correct: false }) },
          `Неправильно −${current.bet}`),
      );
    }
    return h('div', { class: 'controls' },
      h('button', { class: 'btn btn-primary', onClick: () => this.send({ type: 'finish' }) }, 'Показати результати'),
    );
  }

  // Форма лишається тим самим елементом, поки не зміниться крок: так набране не губиться при оновленнях
  renderFinalPlayerForm() {
    const f = this.state.final;
    const formKey = `${f.phase}|${f.waiting}|${f.loading}|${f.myBet}|${f.myAnswer}`;
    if (this.finalForm?.key === formKey) return this.finalForm.el;
    let el;
    let input = null;
    const status = (text) => h('div', { class: 'buzz-area' }, h('div', { class: 'final-status' }, text));
    if (!f.isPlayer) {
      el = status(f.phase === 'done'
        ? 'Супер гру завершено'
        : 'У супер грі грають ті, у кого більше нуля балів. Дивись, як грають інші.');
    } else if (f.phase === 'bets' && f.myBet === null) {
      input = h('input', {
        type: 'number', min: 0, max: f.maxBet, step: 1, required: true, inputmode: 'numeric',
        placeholder: `0–${f.maxBet}`, 'aria-label': 'Ставка',
      });
      el = h('form', {
        class: 'final-form',
        onSubmit: (event) => {
          event.preventDefault();
          this.sendBet(Number(input.value));
        },
      }, h('label', {}, `Твоя ставка, від 0 до ${formatScore(f.maxBet)}`, input),
      h('button', { class: 'btn btn-primary', type: 'submit' }, 'Поставити'));
    } else if (f.phase === 'bets') {
      el = status(`Твоя ставка: ${formatScore(f.myBet)}. Чекаємо інших гравців`);
    } else if (f.phase === 'question' && f.waiting) {
      el = status('Чекаємо, поки ведучий запустить питання');
    } else if (f.phase === 'question' && f.loading) {
      el = status('Завантаження питання…');
    } else if (f.phase === 'question') {
      input = h('input', { maxlength: 300, required: true, value: f.myAnswer ?? '', 'aria-label': 'Відповідь' });
      el = h('form', {
        class: 'final-form',
        onSubmit: (event) => {
          event.preventDefault();
          if (input.value.trim()) this.sendAnswer(input.value.trim());
        },
      }, h('label', {}, f.myAnswer ? `Надіслано: «${f.myAnswer}». Можна змінити, поки йде час` : 'Твоя відповідь', input),
      h('button', { class: 'btn btn-primary', type: 'submit' }, f.myAnswer ? 'Змінити' : 'Надіслати'));
    } else if (f.phase === 'judging') {
      el = status(`Ведучий перевіряє відповіді. Твоя ставка: ${formatScore(f.myBet ?? 0)}`);
    } else {
      el = status('Супер гру завершено');
    }
    if (input) el = h('div', { class: 'buzz-area' }, el);
    this.finalForm = { key: formKey, el, input, autoSent: false };
    if (input) requestAnimationFrame(() => input.focus());
    return el;
  }

  renderTimeButtons() {
    const cur = this.state.current;
    // У відео й музики є ще своя пауза, після якої кнопка в гравців лишається відкритою
    const what = PLAYING_KINDS.includes(cur.kind) ? ' гри' : '';
    return [
      h('button', { class: 'btn', onClick: () => this.send({ type: 'pause', paused: !cur.paused }) },
        cur.paused ? `▶ Продовжити${what && ' гру'}` : `⏸ Пауза${what}`),
      this.timerValue() === 0
        ? h('button', { class: 'btn', onClick: () => this.send({ type: 'restartTimer' }) }, 'Ще час')
        : null,
    ];
  }

  // Ці кнопки закривають питання, і скасувати це не можна. Тому вони стоять осторонь від решти
  renderClosing(only) {
    return h('div', { class: 'controls-closing' },
      only === 'close' ? null
        : h('button', { class: 'btn', onClick: () => this.send({ type: 'reveal' }) }, 'Показати відповідь'),
      only === 'reveal' ? null
        : h('button', { class: 'btn btn-ghost', onClick: () => this.send({ type: 'close' }) }, 'До табло без показу'),
    );
  }

  renderHostControls() {
    const cur = this.state.current;
    const points = Math.abs(cur.gift?.stake ?? cur.points);
    const positive = (cur.gift?.stake ?? cur.points) >= 0;
    if (cur.phase === 'gift') {
      return h('div', { class: 'controls' },
        ...this.renderGiftActions(cur.gift, true),
        this.renderClosing('close'),
      );
    }
    if (cur.phase === 'buzzed') {
      return h('div', { class: 'controls' },
        h('div', { class: 'controls-status' }, `Відповідає ${this.playerName(cur.buzzer)}`),
        this.renderRace(),
        h('button', { class: 'btn btn-good', onClick: () => this.send({ type: 'correct' }) },
          `Правильно ${positive ? '+' : '−'}${points}`),
        h('button', { class: 'btn btn-bad', onClick: () => this.send({ type: 'wrong' }) },
          `Неправильно ${positive ? '−' : '+'}${points}`),
        h('button', { class: 'btn', onClick: () => this.send({ type: 'pass' }) }, 'Без балів'),
        ...this.renderTimeButtons(),
      );
    }
    if (cur.phase === 'open' && cur.waiting) {
      return this.renderStartControls(cur,
        this.renderClosing(),
      );
    }
    if (cur.phase === 'open' && cur.loading) {
      return h('div', { class: 'controls' },
        h('div', { class: 'controls-status' }, `Чекаємо, поки завантажать файл: ${cur.loadingNames.join(', ')}`),
        h('button', { class: 'btn btn-primary', onClick: () => this.send({ type: 'startNow' }) }, 'Почати зараз'),
        this.renderClosing(),
      );
    }
    if (cur.phase === 'open' && cur.gift) {
      // На дарунок відповідає один гравець, тож ведучий оцінює відповідь і без натискання кнопки
      return h('div', { class: 'controls' },
        h('div', { class: 'controls-status' }, cur.paused ? 'Пауза' : `Відповідає ${cur.gift.toName}`),
        h('button', { class: 'btn btn-good', onClick: () => this.send({ type: 'correct' }) },
          `Правильно ${positive ? '+' : '−'}${points}`),
        h('button', { class: 'btn btn-bad', onClick: () => this.send({ type: 'wrong' }) },
          `Неправильно ${positive ? '−' : '+'}${points}`),
        ...this.renderTimeButtons(),
        cur.kind === 'text' && cur.text.length < cur.textLength
          ? h('button', { class: 'btn', onClick: () => this.send({ type: 'showText' }) }, 'Показати весь текст')
          : null,
        this.renderClosing('reveal'),
      );
    }
    if (cur.phase === 'open') {
      const players = this.state.players;
      const left = players.filter((p) => !cur.lockedOut.includes(p.id)).length;
      let status = 'Кнопка відкрита: чекаємо, хто натисне першим';
      if (players.length === 0) status = 'Гравців ще немає';
      else if (left === 0) status = 'Усі гравці вже спробували';
      else if (cur.paused) status = 'Пауза: кнопка закрита для гравців';
      else if (this.timerValue() === 0) status = 'Час вийшов: кнопка закрита для гравців';
      return h('div', { class: 'controls' },
        h('div', { class: 'controls-status' }, status),
        ...this.renderTimeButtons(),
        cur.kind === 'text' && cur.text.length < cur.textLength
          ? h('button', { class: 'btn', onClick: () => this.send({ type: 'showText' }) }, 'Показати весь текст')
          : null,
        this.renderClosing(),
      );
    }
    return h('div', { class: 'controls' },
      h('button', { class: 'btn btn-primary', onClick: () => this.send({ type: 'close' }) }, 'До табло'),
    );
  }

  // Наскільки той, хто відповідає, випередив решту
  renderRace() {
    const { race } = this.state.current;
    if (race.length < 2) return null;
    const seconds = (entry) => `${(entry.gapMs / 1000).toFixed(3).replace('.', ',')}\u00a0с`;
    const [winner, ...others] = race;
    const mine = others.find((entry) => entry.id === this.state.me);
    const list = others.map((entry) => `${entry.name} +${seconds(entry)}`).join(', ');
    let text = `${winner.name} швидше! ${list}`;
    if (winner.id === this.state.me) text = `Ти швидше! ${list}`;
    else if (mine) text = `${winner.name} швидше! Тобі забракло ${seconds(mine)}`;
    return h('div', { class: 'race', role: 'status' }, text);
  }

  renderBuzzer() {
    const s = this.state;
    const cur = s.current;
    const gift = cur.gift;
    if (cur.phase === 'gift') {
      const myTurn = gift.stage === 'choose' ? gift.from === s.me : gift.to === s.me;
      if (myTurn) return h('div', { class: 'controls gift-actions' }, ...this.renderGiftActions(gift, false));
      return h('div', { class: 'buzz-area' }, h('div', { class: 'final-status' }, gift.stage === 'choose'
        ? (gift.from ? `${gift.fromName} обирає, кому подарувати питання` : 'Ведучий обирає, кому дістанеться питання')
        : `${gift.toName} обирає ціну питання`));
    }
    let label;
    let mine = false;
    if (gift && cur.phase === 'open' && gift.to !== s.me) {
      label = `Відповідає ${gift.toName}`;
    } else if (cur.phase === 'buzzed') {
      mine = cur.buzzer === s.me;
      label = mine ? 'Твоя черга: відповідай голосом або в чаті!' : `Відповідає ${this.playerName(cur.buzzer)}`;
    } else if (cur.phase === 'revealed') {
      label = 'Питання закрито';
    } else if (cur.waiting) {
      label = 'Приготуйся…';
    } else if (cur.loading) {
      label = 'Завантаження…';
    } else if (cur.pressed) {
      label = 'Натиснуто…';
    } else if (cur.paused) {
      label = 'Пауза';
    } else if (cur.lockedOut.includes(s.me)) {
      label = 'Твоя спроба вже використана';
    } else if (this.timerValue() === 0) {
      label = 'Час вийшов';
    } else {
      label = 'ВІДПОВІСТИ';
    }
    const late = this.canPressLate();
    return h('div', { class: 'buzz-area' },
      this.renderRace(),
      h('button', {
        class: `buzz${mine ? ' is-mine' : ''}${late ? ' is-late' : ''}`,
        disabled: !this.canBuzz() && !late,
        onClick: () => this.buzz(),
      }, label),
    );
  }

  renderScores() {
    const s = this.state;
    const cur = s.current;
    if (s.players.length === 0) {
      return h('div', { class: 'scores' },
        h('div', { class: 'no-players' }, s.role === 'host'
          ? (this.state.isPublic
            ? 'Гравців ще немає. Гра вже в списку публічних ігор, або натисни «Запросити» й передай посилання.'
            : 'Гравців ще немає. Натисни «Запросити» і передай їм посилання та пароль.')
          : 'Чекаємо гравців'),
      );
    }
    return h('div', { class: 'scores' }, s.players.map((player) => {
      const classes = ['score-card'];
      if (player.id === s.me) classes.push('is-me');
      if (cur?.buzzer === player.id) classes.push('is-buzzer');
      if (cur?.lockedOut.includes(player.id)) classes.push('is-locked');
      if (!player.online) classes.push('is-offline');
      const content = [
        h('div', { class: 'score-name' }, player.name),
        h('div', { class: `score-value${player.score < 0 ? ' is-negative' : ''}` }, formatScore(player.score)),
      ];
      if (s.role !== 'host') return h('div', { class: classes.join(' ') }, content);
      return h('button', {
        class: classes.join(' '),
        title: 'Бали й історія відповідей',
        onClick: () => this.playerDialog(player),
      }, content);
    }));
  }

  renderFinish() {
    const s = this.state;
    this.stopPlayback();
    this.stopAnswerMedia();
    const standings = [...s.players].sort((a, b) => b.score - a.score);
    return h('div', { class: 'finish' },
      h('h2', {}, 'Результати'),
      standings.length
        ? h('ol', { class: 'standings' }, standings.map((player) =>
            h('li', {}, h('span', {}, player.name), h('span', {}, formatScore(player.score)))))
        : h('p', {}, 'Гравців не було'),
      s.role === 'host'
        ? h('div', { class: 'dialog-actions' },
            h('button', { class: 'btn', onClick: () => this.send({ type: 'resume' }) }, 'Повернутися до табло'),
            h('a', { class: 'btn', href: '/rooms' }, 'Мої кімнати'),
          )
        : null,
    );
  }

  openDialog(...content) {
    const dialog = h('dialog', {}, h('div', { class: 'dialog-body' }, content));
    dialog.addEventListener('close', () => dialog.remove());
    document.body.append(dialog);
    dialog.showModal();
    return dialog;
  }

  async inviteDialog() {
    const { hostname, origin } = location;
    const local = hostname === 'localhost' || hostname === '127.0.0.1';
    let base = origin;
    let note = null;
    if (local) {
      const { lan } = await api(`/api/rooms/${this.code}/info`).catch(() => ({ lan: [] }));
      base = lan[0] || origin;
      note = lan.length
        ? 'Це посилання працює в одній мережі Wi-Fi. Друзям в інших мережах надішли адресу тунелю (дивись README).'
        : 'Режим розробки працює лише на цьому компʼютері. Щоб запросити інших, запусти сайт через start.bat.';
    }
    const link = `${base}/r/${this.code}`;
    const copy = h('button', {
      class: 'btn btn-primary',
      onClick: async () => {
        try {
          await navigator.clipboard.writeText(link);
          copy.textContent = 'Скопійовано';
        } catch {
          copy.textContent = this.codeHidden ? 'Покажи код і виділи посилання' : 'Виділи посилання вручну';
        }
      },
    }, 'Копіювати');
    const dialog = this.openDialog(
      h('h2', {}, 'Запросити гравців'),
      h('div', { class: 'invite-link' }, this.codeHidden ? `${base}/r/${HIDDEN_CODE}` : link),
      this.codeHidden ? h('p', { class: 'muted' }, 'Код приховано, але кнопка копіює справжнє посилання.') : null,
      h('p', { class: 'muted' }, this.state.isPublic
        ? `Це публічна гра: пароль не потрібен, і вона є в списку публічних ігор. Місць: ${this.state.maxPlayers}.`
        : `Передай гравцям також пароль кімнати. Місць: ${this.state.maxPlayers}.`),
      note ? h('p', { class: 'muted' }, note) : null,
      h('div', { class: 'dialog-actions' },
        copy,
        h('button', { class: 'btn', onClick: () => dialog.close() }, 'Закрити'),
      ),
    );
  }

  pointsDialog() {
    const { multiplier } = this.state;
    const input = h('input', { type: 'number', min: 0, step: 'any', value: 2, required: true, 'aria-label': 'Множник' });
    const dialog = this.openDialog(
      h('form', {
        class: 'dialog-body',
        onSubmit: (event) => {
          event.preventDefault();
          const value = Number(input.value);
          if (!(value > 0)) return;
          this.send({ type: 'multiplyPoints', value });
          dialog.close();
        },
      },
      h('h2', {}, 'Бали за питання'),
      h('p', { class: 'muted' }, multiplier === 1
        ? 'Зараз бали такі, як у квізі.'
        : `Зараз бали помножено на ${formatMultiplier(multiplier)}.`),
      h('label', {}, 'Помножити всі бали питань на', input),
      h('p', { class: 'muted' }, 'Наприклад, 2 подвоїть табло, а 0.5 зменшить бали вдвічі. Бали гравців не змінюються.'),
      h('div', { class: 'dialog-actions' },
        multiplier !== 1
          ? h('button', {
              class: 'btn btn-ghost',
              type: 'button',
              onClick: () => {
                this.send({ type: 'resetPoints' });
                dialog.close();
              },
            }, 'Вернути до сталих балів за питання')
          : null,
        h('button', { class: 'btn', type: 'button', onClick: () => dialog.close() }, 'Скасувати'),
        h('button', { class: 'btn btn-primary', type: 'submit' }, 'Помножити'),
      )),
    );
    input.select();
  }

  renderHistoryEntry(entry) {
    const isQuestion = entry.kind !== undefined;
    const place = [entry.round, entry.result.startsWith('final') ? 'Супер гра' : null, entry.theme,
      entry.gift ? 'дарунок' : null].filter(Boolean).join(' · ');
    return h('li', { class: entry.delta < 0 ? 'is-minus' : entry.delta > 0 ? 'is-plus' : '' },
      h('div', { class: 'player-history-head' },
        h('span', {}, HISTORY_RESULTS[entry.result]),
        h('strong', {}, entry.delta ? formatDelta(entry.delta) : '0'),
      ),
      isQuestion ? h('div', { class: 'player-history-question' }, entry.text || KIND_NAMES[entry.kind]) : null,
      isQuestion
        ? h('div', {}, h('span', { class: 'muted' }, 'Відповідь гравця: '),
            entry.said.length ? entry.said.join(' / ') : h('span', { class: 'muted' }, 'голосом або без відповіді'))
        : null,
      isQuestion ? h('div', {}, h('span', { class: 'muted' }, 'Правильна: '), entry.answer || '—') : null,
      h('div', { class: 'player-history-note' }, [
        new Date(entry.time * 1000).toLocaleTimeString('uk-UA'), place, `рахунок ${formatScore(entry.score)}`,
      ].filter(Boolean).join(' · ')),
    );
  }

  async loadHistory(player, mount) {
    try {
      const { history } = await api(`/api/rooms/${this.code}/players/${player.id}/history`);
      mount.replaceChildren(history.length
        ? h('ul', { class: 'player-history', tabindex: 0, 'aria-label': 'Історія відповідей' },
            history.map((entry) => this.renderHistoryEntry(entry)))
        : h('p', { class: 'muted' }, 'Ще немає відповідей і змін балів.'));
    } catch (err) {
      mount.replaceChildren(h('p', { class: 'error', role: 'alert' }, err.message));
    }
  }

  playerDialog(player) {
    const history = h('div', {}, h('p', { class: 'muted' }, 'Завантаження…'));
    const input = h('input', { type: 'number', step: 1, value: player.score, required: true });
    const dialog = this.openDialog(
      h('form', {
        class: 'dialog-body',
        onSubmit: (event) => {
          event.preventDefault();
          this.send({ type: 'setScore', playerId: player.id, score: Number(input.value) });
          dialog.close();
        },
      },
      h('h2', {}, player.name),
      h('label', {}, 'Бали', input),
      h('div', { class: 'dialog-actions' },
        h('button', {
          class: 'btn btn-ghost',
          type: 'button',
          onClick: () => {
            if (!confirm(`Прибрати гравця ${player.name} з гри?`)) return;
            this.send({ type: 'kick', playerId: player.id });
            dialog.close();
          },
        }, 'Прибрати з гри'),
        h('button', { class: 'btn', type: 'button', onClick: () => dialog.close() }, 'Скасувати'),
        h('button', { class: 'btn btn-primary', type: 'submit' }, 'Зберегти'),
      ),
      h('h3', {}, 'Історія'),
      history),
    );
    dialog.classList.add('player-dialog');
    this.loadHistory(player, history);
    input.select();
  }
}
