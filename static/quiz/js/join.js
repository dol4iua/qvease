import { api, h, messagePage, root, storageGet, storageSet } from './util.js';

export async function joinPage(code) {
  let info;
  try {
    info = await api(`/api/rooms/${code}/join-info`);
  } catch (err) {
    messagePage('Не вдалося відкрити кімнату', err.message);
    return;
  }

  async function enter(body) {
    const { token } = await api(`/api/rooms/${code}/join`, { method: 'POST', body });
    storageSet(`player:${code}`, token);
    location.reload();
  }

  if (info.returning) {
    enter({}).catch((err) => messagePage('Не вдалося повернутися в кімнату', err.message));
    return;
  }

  // Зареєстрований гравець грає під ніком із профілю, решта придумують нік тут
  const nameInput = info.nickname ? null : h('input', {
    value: storageGet('playerName') || '',
    maxlength: 20,
    autocomplete: 'nickname',
    required: true,
  });
  const passwordInput = info.hasPassword ? h('input', { type: 'password', autocomplete: 'off', required: true }) : null;
  const error = h('p', { class: 'error', role: 'alert' });
  const submit = h('button', { class: 'btn btn-primary', type: 'submit' }, 'Увійти в гру');

  async function onSubmit(event) {
    event.preventDefault();
    error.textContent = '';
    submit.disabled = true;
    const name = nameInput?.value.trim();
    try {
      if (name) storageSet('playerName', name);
      await enter({ name, password: passwordInput?.value });
    } catch (err) {
      error.textContent = err.message;
      submit.disabled = false;
    }
  }

  const next = encodeURIComponent(location.pathname);
  root.replaceChildren(
    h('main', { class: 'center-page' },
      h('h1', { class: 'logo' }, info.title),
      h('p', { class: 'muted' }, `Кімната ${code} · гравців: ${info.players} із ${info.maxPlayers}`),
      h('form', { class: 'card', onSubmit },
        nameInput
          ? h('label', {}, 'Придумай нікнейм', nameInput)
          : h('p', { class: 'join-nick' }, 'Ти граєш як ', h('strong', {}, info.nickname), '. ',
              h('a', { href: '/profile' }, 'Змінити в профілі')),
        passwordInput ? h('label', {}, 'Пароль кімнати (його дає ведучий)', passwordInput) : null,
        error,
        submit,
      ),
      nameInput ? h('a', { href: `/login?next=${next}` }, 'Маєш акаунт? Увійди') : null,
    ),
  );
  (nameInput?.value ? passwordInput : nameInput ?? passwordInput)?.focus();
}
