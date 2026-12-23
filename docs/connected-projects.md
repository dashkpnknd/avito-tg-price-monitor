# Connected projects

Runtime project credentials and spreadsheet IDs are stored only in the server's
`/opt/avito-price-monitor/data/projects.json`, never in Git. Telegram topic
bindings are stored in `data/telegram-topics.json` on the same server.

| Connected (MSK) | Project | Client tabs | Price mismatch delay | Telegram topic |
| --- | --- | --- | --- | --- |
| 2026-11-13 | APPHUB \| Екатеринбург | Телефоны, Макбуки, Айпады, Часы, Наушники, ПС, Дайсон | 5 hours | 3287 |
| 2026-11-13 | KingStore Екатеринбург | Телефоны, Макбуки, Айпады, Часы, Наушники, ПС, Дайсон | 5 hours | 3288 |
| 2026-11-25 | Москва DMstore | Все листы прайса с ценой | 5 hours | 3870 |
| 2026-12-07 | ReBro \| Оренбург | Телефоны, Макбуки, Айпады, Часы, Наушники, ПС, Дайсон | 5 hours | 4049 |
| 2026-12-11 | KingStore Иваново | Все листы прайса с ценой | 5 hours | 4117 |
| 2026-12-11 | MacMore 1 аккаунт | Общий прайс MacMore, отдельная автозагрузка и аккаунт Avito | 5 hours | 4118 |
| 2026-12-11 | MacMore 2 аккаунт | Общий прайс MacMore, отдельная автозагрузка и аккаунт Avito | 5 hours | 4119 |
| 2026-12-11 | MacMore 3 аккаунт | Общий прайс MacMore, отдельная автозагрузка и аккаунт Avito | 5 hours | 4120 |
| 2026-12-11 | MacMore 4 аккаунт | Общий прайс MacMore, отдельная автозагрузка и аккаунт Avito | 5 hours | 4121 |
| 2026-12-11 | MacMore 5 аккаунт | Общий прайс MacMore, отдельная автозагрузка и аккаунт Avito | 5 hours | 4122 |
| 2026-12-11 | Мобилакс \| Орел | Все листы прайса с ценой | 5 hours | 4123 |
| 2026-12-17 | ЭППЛ Сити | Все листы прайса с ценой | 5 hours | 4390 |
| 2026-12-18 | IPrice \| Орел | Все листы прайса с ценой | 5 hours | 4397 |
| 2026-12-18 | APPHUB \| Екатеринбург 2 аккаунт | Все листы прайса с ценой | 5 hours | 4398 |
| 2026-12-18 | KingStore Екатеринбург 2 аккаунт | Все листы прайса с ценой | 5 hours | 4399 |
| 2026-12-21 | Айпапа Тверь | Все листы прайса с ценой | 5 hours | 4413 |

These projects use the regular hourly scheduler. Avito credentials stay in the
server registry and are not committed to Git.

Each MacMore account has its own monitor state and Telegram topic, so its
statistics and reports remain separate despite the shared client price sheet.

Йошкар-Ола was removed from the monitor registry on 2026-12-02. Its Telegram
topic was retained, while the bot's last report was deleted.

LimeStore Гатчина, the original base project, was disabled on 2026-12-10 with
`monitor_enabled: false` in the server's `config.json`. Registry projects remain
active; the base project's Telegram topic is retained.

On 2026-12-15 the Sachkoff store | Омск monitor and its setup sheet were
switched to the client workbook used by the active price update script.
The existing project ID, state and Telegram topic were retained. When a
client changes workbooks, match the autoload workbook in the script's
Параметры tab and update the client link in both monitor settings.

9:41 Калуга was removed from the monitor registry on 2026-12-16.
Its Telegram topic and saved state were retained.

On 2026-12-23 the retired Omsk workbook reproduced all 433 client prices
from an incorrect report. The optional server file
`data/retired-client-sheets.json` maps each autoload workbook ID to a
dictionary of retired client workbook IDs and their verified replacements.
Only an exact pair redirects. A new client workbook remains selectable,
and the existing state file and Telegram topic are preserved.
