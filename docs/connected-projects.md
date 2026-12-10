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

These projects use the regular hourly scheduler. Avito credentials stay in the
server registry and are not committed to Git.

Йошкар-Ола was removed from the monitor registry on 2026-12-02. Its Telegram
topic was retained, while the bot's last report was deleted.

LimeStore Гатчина, the original base project, was disabled on 2026-12-10 with
`monitor_enabled: false` in the server's `config.json`. Registry projects remain
active; the base project's Telegram topic is retained.
