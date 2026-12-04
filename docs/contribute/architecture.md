--8<-- "ARCHITECTURE.md:head"

![Animation: Kael's counter in server 22 and Kael's badge in server 33 both show 2. Kael clicks +1. The callback's dispatch_scoped() sends a SCOPED_UPDATE action to the store. LoggingMiddleware logs it and passes it on. The reducer works on a copy of the state, and the store keeps it, with user:100 now at 3. Both views list SCOPED_UPDATE and their selectors return 3, was 2, so each redraws: the counter's edit answers the click, and the badge edits its own message.](../assets/learn/how-it-thinks/flow.svg)

--8<-- "ARCHITECTURE.md:flow"

![Diagram: one panel's life and the question each moment asks. Kael's /hub sends the panel: how many can be open, Pillar 2, instance_limit. Mira clicks Settings and is refused: who can click, Pillar 1, owner_only. Kael clicks Settings, and push() shows the Settings screen on the same message: where does it go next, Pillar 5, push() and pop(). The hub and the Settings screen share one session: which views share it, Pillar 4, shared_data. Three minutes pass with no click, and the panel closes: how long does it live, Pillar 3, timeout.](../assets/learn/pillars/life.svg)

--8<-- "ARCHITECTURE.md:rest"
