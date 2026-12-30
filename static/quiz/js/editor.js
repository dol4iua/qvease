import { api, formatScore, h, messagePage, root } from './util.js';

const KINDS = [['text', 'Текст'], ['image', 'Картинка'], ['video', 'Відео'], ['audio', 'Музика або звук']];
// Розширення поруч із типами: Windows інколи не знає типу файлу звуку і без них не показав би файл у виборі
const ACCEPT = {
  image: 'image/png,image/jpeg,image/webp,image/gif',
  video: 'video/mp4,video/webm',
  audio: 'audio/mpeg,audio/mp4,audio/ogg,audio/wav,audio/flac,.mp3,.m4a,.ogg,.wav,.flac',
};
const SAVE_DELAY_MS = 500;

const ANSWER_ACCEPT = `${ACCEPT.image},${ACCEPT.video},${ACCEPT.audio}`;
const AUDIO_FILE = /\.(mp3|m4a|ogg|wav|flac)$/i;
const VIDEO_FILE = /\.(mp4|webm)$/i;

const emptyQuestion = (points) => ({
  points, kind: 'text', text: '', answer: '', media: '', mediaUrl: '', answerMedia: '', answerMediaUrl: '', gift: false,
});
const newTheme = () => ({ name: '', questions: [100, 200, 300, 400, 500].map(emptyQuestion) });
const newRound = (number) => ({ name: `Раунд ${number}`, themes: [newTheme()] });
const newFinal = () => ({ ...emptyQuestion(0), theme: '' });

const hasContent = (question) => question.text.trim() || question.answer.trim() || question.media || question.answerMedia
  || question.theme?.trim();
// Те саме правило, що й на сервері: незаповнені питання в гру не потрапляють
const isFilled = (question) => (question.kind === 'text' ? question.text.trim() : question.media);
const kindLabel = (kind) => KINDS.find(([value]) => value === kind)[1];

const mediaPreview = (url, path, alt, visualClass = 'q-thumb', audioClass = 'q-audio') => {
  if (VIDEO_FILE.test(path)) {
    return h('video', { class: visualClass, src: url, controls: true, playsinline: true, preload: 'metadata' });
  }
  if (AUDIO_FILE.test(path)) return h('audio', { class: audioClass, src: url, controls: true, preload: 'metadata' });
  return h('img', { class: visualClass, src: url, alt });
};

// Вміст питання просто на комірці, щоб перевіряти табло, не відкриваючи кожне питання
const cellContent = (question) => {
  if (question.kind === 'image') {
    return h('img', { class: 'editor-cell-media', src: question.mediaUrl, alt: '', loading: 'lazy' });
  }
  if (question.kind === 'video') {
    // Без #t=0.1 Safari на iPhone лишає замість кадру порожнє місце
    return h('video', {
      class: 'editor-cell-media', src: `${question.mediaUrl}#t=0.1`, muted: true, playsinline: true, preload: 'metadata',
    });
  }
  return h('span', { class: 'editor-cell-text' }, question.text.trim() || '♪');
};

const cellBody = (question, title) => {
  const filled = isFilled(question);
  return [
    h('span', { class: 'editor-cell-head' },
      h('span', { class: 'editor-cell-points' }, title),
      h('span', { class: 'editor-cell-kind' }, filled ? kindLabel(question.kind) : 'порожньо'),
      question.gift ? h('span', { class: 'editor-cell-gift' }, '🎁 дарунок') : null,
    ),
    filled ? cellContent(question) : null,
  ];
};

class Editor {
  constructor(quiz) {
    this.quiz = quiz;
    this.roundIndex = 0;
    this.dirty = false;
    this.saving = null;
    this.timer = null;
    this.board = null;
    this.isNew = new URLSearchParams(location.search).has('new');
    this.status = h('span', { class: 'save-status', role: 'status' }, 'Збережено');
    this.error = h('p', { class: 'error', role: 'alert' });
    window.addEventListener('beforeunload', (event) => {
      if (this.dirty) event.preventDefault();
    });
  }

  get round() {
    return this.quiz.rounds[this.roundIndex];
  }

  touch() {
    this.dirty = true;
    this.setStatus('Збереження…');
    clearTimeout(this.timer);
    this.timer = setTimeout(() => this.save().catch(() => {}), SAVE_DELAY_MS);
  }

  setStatus(text, isError = false) {
    this.status.textContent = text;
    this.status.classList.toggle('is-error', isError);
  }

  async save() {
    clearTimeout(this.timer);
    // Збереження йдуть по черзі, щоб старіша версія не перезаписала новішу
    while (this.saving) await this.saving.catch(() => {});
    if (!this.dirty) return;
    this.dirty = false;
    this.saving = api(`/api/quizzes/${this.quiz.id}`, {
      method: 'PUT',
      body: {
        title: this.quiz.title,
        isPublic: this.quiz.isPublic,
        tags: this.quiz.tags,
        rounds: this.quiz.rounds,
        final: this.quiz.final,
      },
    });
    try {
      await this.saving;
      if (!this.dirty) this.setStatus('Збережено');
    } catch (err) {
      this.dirty = true;
      this.setStatus('Не збережено', true);
      throw err;
    } finally {
      this.saving = null;
    }
  }

  async leaveTo(url) {
    this.error.textContent = '';
    try {
      await this.save();
      location.href = url;
    } catch (err) {
      this.error.textContent = err.message;
    }
  }

  finish() {
    if (!this.quiz.title.trim()) {
      this.error.textContent = 'Напиши назву квіза';
      root.querySelector('.editor-title').focus();
      return;
    }
    this.leaveTo('/profile');
  }

  change(action) {
    action();
    this.touch();
    this.render();
  }

  render() {
    const scrollY = window.scrollY;
    const scrollLeft = this.board?.scrollLeft ?? 0;
    this.board = this.round ? this.renderBoard() : null;
    root.replaceChildren(
      h('main', { class: 'page' },
        h('div', { class: 'editor-head' },
          h('button', { class: 'btn btn-ghost', onClick: () => this.leaveTo('/profile') }, '← Профіль'),
          h('input', {
            class: 'editor-title',
            value: this.quiz.title,
            placeholder: 'Назва квіза',
            'aria-label': 'Назва квіза',
            maxlength: 120,
            onInput: (event) => {
              this.quiz.title = event.target.value;
              this.error.textContent = '';
              this.touch();
            },
          }),
          this.status,
          h('button', { class: 'btn btn-primary', onClick: () => this.finish() }, this.isNew ? 'Створити квіз' : 'Зберегти'),
        ),
        this.error,
        this.renderSettings(),
        this.renderRoundTabs(),
        this.round ? this.renderRoundHead() : h('div', { class: 'empty' }, 'Додай перший раунд'),
        this.board,
        this.renderFinal(),
      ),
    );
    if (this.board) this.board.scrollLeft = scrollLeft;
    window.scrollTo(0, scrollY);
  }

  toggleTag(slug) {
    const { tags } = this.quiz;
    this.change(() => {
      if (tags.includes(slug)) tags.splice(tags.indexOf(slug), 1);
      else tags.push(slug);
    });
  }

  renderSettings() {
    const { allTags, isPublic, maxTags, tags } = this.quiz;
    return h('section', { class: 'quiz-settings' },
      h('div', { class: 'muted' }, `Хештеги, до ${maxTags}`),
      h('div', { class: 'tag-list' }, allTags.map(({ slug, name }) => {
        const selected = tags.includes(slug);
        return h('button', {
          class: `tag${selected ? ' is-active' : ''}`,
          'aria-pressed': selected ? 'true' : 'false',
          disabled: !selected && tags.length >= maxTags,
          onClick: () => this.toggleTag(slug),
        }, `#${name}`);
      })),
      h('label', { class: 'public-toggle' },
        h('input', {
          type: 'checkbox',
          checked: isPublic,
          onChange: (event) => this.change(() => {
            this.quiz.isPublic = event.target.checked;
          }),
        }),
        'Доступний всім',
      ),
      h('p', { class: 'field-help' }, isPublic
        ? 'Квіз буде на головній сторінці, і інші зможуть у нього грати. Для цього потрібні назва й хоча б одне заповнене питання.'
        : 'Квіз бачиш лише ти.'),
    );
  }

  renderRoundTabs() {
    const rounds = this.quiz.rounds;
    return h('div', { class: 'round-tabs', role: 'tablist' },
      rounds.map((round, index) =>
        h('button', {
          class: `btn${index === this.roundIndex ? ' btn-primary' : ''}`,
          role: 'tab',
          'aria-selected': index === this.roundIndex ? 'true' : 'false',
          onClick: () => {
            this.roundIndex = index;
            this.render();
          },
        }, round.name || `Раунд ${index + 1}`),
      ),
      h('button', {
        class: 'btn btn-ghost',
        onClick: () => this.change(() => {
          rounds.push(newRound(rounds.length + 1));
          this.roundIndex = rounds.length - 1;
        }),
      }, '+ Раунд'),
    );
  }

  renderRoundHead() {
    const round = this.round;
    return h('div', { class: 'round-head' },
      h('label', { class: 'round-name' }, 'Назва раунду',
        h('input', {
          value: round.name,
          maxlength: 120,
          onInput: (event) => {
            round.name = event.target.value;
            this.touch();
          },
        }),
      ),
      h('button', {
        class: 'btn btn-ghost',
        onClick: () => {
          const used = round.themes.some((theme) => theme.name || theme.questions.some(hasContent));
          if (used && !confirm(`Видалити «${round.name}» разом із темами й питаннями?`)) return;
          this.change(() => {
            this.quiz.rounds.splice(this.roundIndex, 1);
            this.roundIndex = Math.max(0, this.roundIndex - 1);
          });
        },
      }, 'Видалити раунд'),
    );
  }

  renderFinal() {
    const { final } = this.quiz;
    return h('section', { class: 'editor-final' },
      h('h2', {}, 'Супер гра'),
      h('p', { class: 'field-help' },
        'Останнє питання гри. Гравці бачать лише тему й ставлять частину своїх балів, потім отримують питання й пишуть '
          + 'відповідь. Правильна відповідь додає ставку, неправильна знімає її.'),
      final
        ? h('div', { class: 'editor-final-card' },
            h('button', {
              class: `editor-cell${isFilled(final) ? '' : ' is-empty'}`,
              onClick: () => this.openQuestion(null, final),
            }, cellBody(final, final.theme || 'Без теми')),
          )
        : h('button', {
            class: 'btn',
            onClick: () => {
              this.change(() => { this.quiz.final = newFinal(); });
              this.openQuestion(null, this.quiz.final);
            },
          }, '+ Супер питання'),
    );
  }

  renderBoard() {
    const round = this.round;
    return h('div', { class: 'editor-board' },
      round.themes.map((theme, index) => this.renderColumn(theme, index)),
      h('button', {
        class: 'editor-add-theme',
        onClick: () => this.change(() => round.themes.push(newTheme())),
      }, '+ Тема'),
    );
  }

  moveTheme(index, delta) {
    const themes = this.round.themes;
    this.change(() => {
      [themes[index], themes[index + delta]] = [themes[index + delta], themes[index]];
    });
  }

  renderColumn(theme, index) {
    const themes = this.round.themes;
    // Бали можна змінити будь-якої миті, а на табло найбільші завжди зверху
    theme.questions.sort((a, b) => b.points - a.points);
    return h('section', { class: 'editor-column' },
      h('div', { class: 'editor-theme' },
        h('textarea', {
          rows: 3,
          value: theme.name,
          placeholder: 'Назва теми',
          'aria-label': 'Назва теми',
          maxlength: 120,
          onKeydown: (event) => {
            if (event.key === 'Enter') event.preventDefault();
          },
          onInput: (event) => {
            theme.name = event.target.value;
            this.touch();
          },
        }),
        h('div', { class: 'editor-theme-tools' },
          h('button', {
            'aria-label': 'Перемістити тему ліворуч',
            title: 'Ліворуч',
            disabled: index === 0,
            onClick: () => this.moveTheme(index, -1),
          }, '←'),
          h('button', {
            'aria-label': 'Перемістити тему праворуч',
            title: 'Праворуч',
            disabled: index === themes.length - 1,
            onClick: () => this.moveTheme(index, 1),
          }, '→'),
          h('button', {
            'aria-label': 'Видалити тему',
            title: 'Видалити тему',
            onClick: () => {
              if ((theme.name || theme.questions.some(hasContent))
                && !confirm(`Видалити тему «${theme.name || 'Без назви'}» разом із питаннями?`)) return;
              this.change(() => themes.splice(index, 1));
            },
          }, '✕'),
        ),
      ),
      theme.questions.map((question) => this.renderCell(theme, question)),
      h('button', {
        class: 'editor-add-cell',
        'aria-label': `Додати питання в тему ${theme.name || 'без назви'}`,
        onClick: () => this.change(() => {
          const highest = theme.questions[0];
          theme.questions.push(emptyQuestion(highest ? highest.points + 100 : 100));
        }),
      }, '+'),
    );
  }

  renderCell(theme, question) {
    const filled = isFilled(question);
    const points = formatScore(question.points);
    return h('button', {
      class: `editor-cell${filled ? '' : ' is-empty'}`,
      'aria-label': `${theme.name || 'Без назви'}, ${points}: ${filled ? kindLabel(question.kind) : 'порожнє питання'}`
        + (filled && question.text.trim() ? `, ${question.text.trim()}` : '')
        + (question.gift ? ', питання-дарунок' : ''),
      onClick: () => this.openQuestion(theme, question),
    }, cellBody(question, points));
  }

  // Ті самі класи, що й у грі: автор бачить питання таким, яким його побачать гравці
  openPreview(theme, question) {
    const { answer, answerMedia, answerMediaUrl, kind, media, mediaUrl, text } = question;
    const themeName = theme ? theme.name : question.theme;
    const answerEl = h('div', { class: 'answer', hidden: true },
      answer || (answerMedia ? null : '—'),
      answerMedia
        ? mediaPreview(answerMediaUrl, answerMedia, 'Картинка до відповіді', 'answer-media', 'answer-audio')
        : null,
    );
    const toggle = h('button', {
      class: 'btn',
      onClick: () => {
        answerEl.hidden = !answerEl.hidden;
        toggle.textContent = answerEl.hidden ? 'Показати відповідь' : 'Сховати відповідь';
        if (answerEl.hidden) answerEl.querySelector('video, audio')?.pause();
        else answerEl.scrollIntoView({ block: 'nearest' });
      },
    }, 'Показати відповідь');
    const dialog = h('dialog', { class: 'preview-dialog', 'aria-label': 'Превʼю питання', onClose: () => dialog.remove() },
      h('div', { class: 'stage' },
        h('div', { class: 'question' },
          h('div', { class: 'question-head' },
            h('span', {}, `${question.gift ? '🎁 ' : ''}${themeName || 'Без назви'}`),
            theme ? h('span', {}, formatScore(question.points)) : null,
          ),
          h('div', { class: 'question-body' },
            kind === 'audio' ? h('div', { class: 'audio-note', 'aria-hidden': 'true' }, '♪') : null,
            kind === 'text' ? null : mediaPreview(mediaUrl, media, 'Картинка до питання', 'question-image', 'answer-audio'),
            text ? h('div', { class: `question-text${kind === 'text' ? ' is-typed' : ''}` }, text) : null,
            answerEl,
          ),
        ),
      ),
      h('div', { class: 'controls' },
        toggle,
        h('button', { class: 'btn btn-primary', onClick: () => dialog.close() }, 'Закрити'),
      ),
    );
    document.body.append(dialog);
    dialog.showModal();
  }

  openQuestion(theme, question) {
    const error = h('p', { class: 'error', role: 'alert' });
    const body = h('div', { class: 'dialog-body' });
    const dialog = h('dialog', { class: 'question-dialog' }, body);
    // replaceChildren, на відміну від h(), показав би порожній null як текст
    const draw = () => body.replaceChildren(...this.questionForm(theme, question, dialog, draw, error).filter(Boolean));
    dialog.addEventListener('close', () => {
      dialog.remove();
      this.render();
    });
    dialog.addEventListener('paste', (event) => this.pasteImage(event, question, draw, error));
    document.body.append(dialog);
    draw();
    dialog.showModal();
    body.querySelector('textarea').focus();
  }

  // theme === null — це супер питання: замість балів у нього тема, яку гравці бачать під час ставок
  questionForm(theme, question, dialog, draw, error) {
    const isText = question.kind === 'text';
    const isFinal = theme === null;
    return [
      h('h2', {}, isFinal ? 'Супер питання' : theme.name || 'Тема без назви'),
      h('div', { class: 'question-meta' },
        isFinal
          ? h('label', {}, 'Тема (видно під час ставок)',
              h('input', {
                class: 'q-final-theme',
                value: question.theme,
                maxlength: 120,
                onInput: (event) => {
                  question.theme = event.target.value;
                  this.touch();
                },
              }),
            )
          : h('label', {}, 'Бали',
              h('input', {
                class: 'q-points',
                type: 'number',
                step: 1,
                value: question.points,
                onInput: (event) => {
                  question.points = Math.trunc(Number(event.target.value)) || 0;
                  this.touch();
                },
              }),
            ),
        h('label', {}, 'Тип питання',
          h('select', {
            onChange: (event) => {
              question.kind = event.target.value;
              question.media = '';
              question.mediaUrl = '';
              error.textContent = '';
              this.touch();
              draw();
            },
          }, KINDS.map(([value, label]) => h('option', { value, selected: value === question.kind }, label))),
        ),
      ),
      isFinal ? null : h('label', { class: 'public-toggle q-gift' },
        h('input', {
          type: 'checkbox',
          checked: Boolean(question.gift),
          onChange: (event) => {
            question.gift = event.target.checked;
            this.touch();
          },
        }),
        '🎁 Питання-дарунок',
      ),
      isFinal ? null : h('p', { class: 'field-help q-gift-help' },
        'Гравець, який останнім відповів правильно, дарує питання іншому. Той обирає ціну: номінал або ×2, і відповідає сам.'),
      h('div', { class: 'q-question-media' }, this.renderMedia(question, draw, error)),
      h('p', { class: 'muted q-paste-hint' },
        'Картинку можна вставити через Ctrl+V: у питання або, якщо курсор у полі відповіді, до відповіді'),
      h('label', {}, isText ? 'Питання (зʼявлятиметься поступово)' : 'Підпис (необовʼязково)',
        h('textarea', {
          rows: isText ? 4 : 2,
          maxlength: 2000,
          value: question.text,
          onInput: (event) => {
            question.text = event.target.value;
            this.touch();
          },
        }),
      ),
      h('label', {}, 'Відповідь (бачить лише ведучий)',
        h('textarea', {
          class: 'q-answer-text',
          rows: 2,
          maxlength: 1000,
          value: question.answer,
          onInput: (event) => {
            question.answer = event.target.value;
            this.touch();
          },
        }),
      ),
      h('div', { class: 'q-answer-media' },
        h('span', {}, 'Картинка, відео або звук до відповіді (необовʼязково)'),
        this.renderAnswerMedia(question, draw, error),
      ),
      error,
      h('div', { class: 'dialog-actions' },
        h('button', {
          class: 'btn btn-ghost',
          onClick: () => {
            if (hasContent(question) && !confirm('Видалити це питання?')) return;
            if (isFinal) this.quiz.final = null;
            else theme.questions.splice(theme.questions.indexOf(question), 1);
            this.touch();
            dialog.close();
          },
        }, 'Видалити питання'),
        h('button', {
          class: 'btn q-preview',
          onClick: () => {
            error.textContent = isFilled(question) ? '' : 'Для превʼю додай текст питання або файл';
            if (isFilled(question)) this.openPreview(theme, question);
          },
        }, 'Превʼю'),
        h('button', { class: 'btn btn-primary', onClick: () => dialog.close() }, 'Готово'),
      ),
    ];
  }

  // Ctrl+V з картинкою: у відповідь, якщо курсор там або питання вже зі своїм відео чи звуком, інакше в питання
  pasteImage(event, question, draw, error) {
    const data = event.clipboardData;
    const file = [...(data?.files || [])].find((item) => item.type.startsWith('image/'));
    if (!file) return;
    // Word і браузери кладуть поруч із текстом ще й його картинку, а в текстове поле людина вставляє саме текст
    if (event.target.matches('textarea, input') && data.getData('text/plain').trim()) return;
    event.preventDefault();
    const toAnswer = event.target.closest('.q-answer-text, .q-answer-media')
      || ['video', 'audio'].includes(question.kind);
    const slot = event.currentTarget.querySelector(toAnswer ? '.q-answer-media' : '.q-question-media');
    const button = slot?.querySelector('button:not(.btn-small)') || null;
    this.upload('image', file, button, error, ({ media, mediaUrl }) => {
      if (toAnswer) Object.assign(question, { answerMedia: media, answerMediaUrl: mediaUrl });
      else Object.assign(question, { kind: 'image', media, mediaUrl });
    }, draw);
  }

  async upload(kind, file, button, error, apply, draw) {
    error.textContent = '';
    if (button) {
      button.disabled = true;
      button.textContent = 'Завантаження…';
    }
    const form = new FormData();
    form.append('kind', kind);
    form.append('file', file);
    try {
      apply(await api('/api/media', { method: 'POST', form }));
      this.touch();
      draw();
      this.render();
    } catch (err) {
      error.textContent = err.message;
      if (button) {
        button.disabled = false;
        button.textContent = 'Обрати файл';
      }
    }
  }

  renderMedia(question, draw, error) {
    if (question.kind === 'text') return null;
    if (question.media) {
      return h('div', { class: 'q-media' },
        mediaPreview(question.mediaUrl, question.media, 'Картинка до питання'),
        h('button', {
          class: 'btn btn-small',
          onClick: () => {
            Object.assign(question, { media: '', mediaUrl: '' });
            this.touch();
            draw();
          },
        }, 'Прибрати файл'),
      );
    }
    const { kind } = question;
    return this.filePicker(ACCEPT[kind], () => kind, error, draw, ({ media, mediaUrl }) => {
      // Поки файл вантажився, автор міг змінити тип питання
      if (question.kind === kind) Object.assign(question, { media, mediaUrl });
    });
  }

  renderAnswerMedia(question, draw, error) {
    if (question.answerMedia) {
      return h('div', { class: 'q-media' },
        mediaPreview(question.answerMediaUrl, question.answerMedia, 'Картинка до відповіді'),
        h('button', {
          class: 'btn btn-small',
          onClick: () => {
            Object.assign(question, { answerMedia: '', answerMediaUrl: '' });
            this.touch();
            draw();
          },
        }, 'Прибрати файл'),
      );
    }
    // Спершу розширення: файл OGG браузер буває називає відео, хоча в ньому лише звук
    const kindOf = (file) => {
      if (AUDIO_FILE.test(file.name)) return 'audio';
      if (file.type.startsWith('video/')) return 'video';
      return file.type.startsWith('audio/') ? 'audio' : 'image';
    };
    return this.filePicker(ANSWER_ACCEPT, kindOf, error, draw, ({ media, mediaUrl }) => {
      Object.assign(question, { answerMedia: media, answerMediaUrl: mediaUrl });
    });
  }

  filePicker(accept, kindOf, error, draw, apply) {
    const button = h('button', { class: 'btn', onClick: () => input.click() }, 'Обрати файл');
    const input = h('input', {
      type: 'file',
      accept,
      hidden: true,
      onChange: (event) => {
        const file = event.target.files[0];
        if (file) this.upload(kindOf(file), file, button, error, apply, draw);
      },
    });
    return h('div', { class: 'q-media' }, input, button);
  }
}

const match = location.pathname.match(/^\/quizzes\/(\d+)\/edit\/?$/);
api(`/api/quizzes/${match[1]}`)
  .then((quiz) => new Editor(quiz).render())
  .catch((err) => messagePage('Не вдалося відкрити квіз', err.message));
