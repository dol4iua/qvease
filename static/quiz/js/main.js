import { gamePage } from './game.js';
import { messagePage } from './util.js';

const match = location.pathname.match(/^\/(host|r)\/([a-z]+)\/?$/i);

if (match) {
  gamePage(match[2].toUpperCase(), match[1] === 'host' ? 'host' : 'player');
} else {
  messagePage('Сторінку не знайдено');
}
