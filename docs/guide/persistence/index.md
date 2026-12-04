# Persistence

A restart starts a bot with nothing in memory. These pages cover what can be brought back and how: a value kept in
a slot, a panel posted once, and a button whose id says which record it is for. The drawing shows what each leaves
behind while the bot is down. [Choosing an Approach](choosing.md) says which one fits, and
[Setup and Shutdown](setup.md) turns persistence on.

![Diagram: three things a restart can bring back, on one bot with one SQLite file. Kael's count, a saved slot, is kept as a row in cascadeui_application_slots, scoped with Kael's count of 3, and after the restart it is read back: Kael's count is 3. The support desk, a persistent panel, is kept as a row in cascadeui_persistent_views, desk:22, TicketDesk, message 7001, and after the restart it is back on message 7001 and its buttons answer. Close on a ticket, a dynamic button, has no row in the database: its id on the message, ticket:close:4521, is all that is kept, and after the restart Mira's click builds CloseTicket(channel_id=4521).](../../assets/guide/persistence/index/map.svg)

## Pages { #pages }

| Page | For |
|---|---|
| [Choosing an Approach](choosing.md) | What a restart keeps, and which of the three to use |
| [Setup and Shutdown](setup.md) | Turning persistence on in `setup_hook`, and closing it with the bot |
| [Saving Data](saving-data.md) | Marking a slot as saved, what is written and when, and expiry |
| [Panels That Survive Restarts](panels.md) | A posted panel put back on its message at each start, and closing one for good |
| [Dynamic Persistent Buttons](dynamic-buttons.md) | One kind of button on many messages, each click built from its `custom_id` |
| [Backends](backends.md) | Which backend to use, the tables it creates, and several processes on one database |
| [Custom Backends and Raw SQL](custom-backends.md) | Your own data beside the library's, and writing a backend of your own |
| [Migrations, Pruning, and Observability](maintenance.md) | Changing what a panel saves, removing old rows, and watching the writes |

## Related

- [State](../state/index.md): the store and the slots persistence saves
- [Persistence API](../../api/persistence.md): every class, method, and setting these pages use
- [Errors](../../api/errors.md#exception-classes): the exceptions a start can raise
