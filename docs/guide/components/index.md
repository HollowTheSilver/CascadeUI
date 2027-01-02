# Components

The pieces a panel is built from. CascadeUI's components are discord.py's own with the library's checks and
state added, and its builders put them together in shapes Discord accepts. The examples show a view's class.
[Your First Panel](../../learn/first-panel.md) shows how to post one from a command, and
[`redraw()`](../../api/views.md#redraw), which many of them call, redraws the panel after a change.

## Pages

| Page | For |
|---|---|
| [Buttons and Selects](buttons-selects.md) | Single controls, their callbacks, and keeping a pick on screen |
| [Modals and Inputs](modals.md) | Asking for text, choices, or files, and checking the answers |
| [Layout Builders](layout-builders.md) | Cards, labeled values, sections, alerts, and progress bars |
| [Choice and Toggle Controls](choice-controls.md) | Rows of buttons and options, on/off toggles, and tabs |
| [Files and Media](files.md) | Images from a link, and uploads that go with every edit |
| [Layout Rules and Limits](layout-rules.md) | What goes where, what is checked before a send, and generated ids |
| [Grids](grids.md) | Boards of buttons, and boards drawn in emoji |
| [Composites](composites.md) | Paging or opening one part of a panel |
| [Wrappers, Emoji, and V1 Composites](extras.md) | A confirmation, a cooldown, or a loading state on a button |

## Three Kinds of Component { #component-tiers }

A component sends the bot a click, waits in a modal for the person to submit, or only shows something.

### Controls { #tier-1-interactive-components }

Buttons and selects. A click runs the callback you gave the control, and on a CascadeUI view the library
also records it in the state store as a [`COMPONENT_INTERACTION`](../../api/actions.md#component_interaction) action. They work in V1 and V2 views alike.

| CascadeUI class | Built on |
|---|---|
| [`StatefulButton`](../../api/components.md#statefulbutton), and [`PrimaryButton`](../../api/components.md#convenience-buttons), [`SecondaryButton`](../../api/components.md#convenience-buttons), [`SuccessButton`](../../api/components.md#convenience-buttons), [`DangerButton`](../../api/components.md#convenience-buttons), [`ToggleButton`](../../api/components.md#togglebutton) built on it | `discord.ui.Button` |
| [`StatefulSelect`](../../api/components.md#statefulselect), and [`Dropdown`](../../api/components.md#dropdown) built on it | `discord.ui.Select` |
| [`RoleSelect`](../../api/components.md#typed-selects), [`ChannelSelect`](../../api/components.md#typed-selects), [`UserSelect`](../../api/components.md#typed-selects), [`MentionableSelect`](../../api/components.md#typed-selects) | discord.py's select of the same name |

[`LinkButton`](../../api/components.md#linkbutton) is a button too, but it opens a web address and sends the bot no click. See
[Buttons and Selects](buttons-selects.md), and [Choice and Toggle Controls](choice-controls.md) for rows of
controls built for you.

### Modal Inputs { #tier-2-modal-inputs }

[`TextInput`](../../api/components.md#textinput), [`Checkbox`](../../api/components.md#checkbox), [`CheckboxGroup`](../../api/components.md#checkboxgroup), [`RadioGroup`](../../api/components.md#radiogroup), [`SelectInput`](../../api/components.md#selectinput), and [`FileUpload`](../../api/components.md#fileupload) live in a [`Modal`](../../api/components.md#modal). Each builds
discord.py's input of the same name (`SelectInput`, a select) under its label, and none sends anything on its own: when the person
submits, the modal hands every answer to your callback at once, and, given `view_id=`, records one
[`MODAL_SUBMITTED`](../../api/actions.md#modal_submitted) action. Each takes its id from its label and can carry validators. What each answer
holds is listed in [Modals and Inputs](modals.md#the-five-inputs).

### Display Components { #tier-3-display-only-components }

`TextDisplay`, `Container`, `Section`, `Separator`, `MediaGallery`, `Thumbnail`, and `File` show content and
send no clicks. An `ActionRow` holds controls, and a `Section` can hold one beside its text. The builders
([`card()`](../../api/components.md#card), [`key_value()`](../../api/components.md#key_value), [`alert()`](../../api/components.md#alert), [`divider()`](../../api/components.md#divider), [`gallery()`](../../api/components.md#gallery), and the rest) put them together for you: see
[Layout Builders](layout-builders.md), [Files and Media](files.md), and
[Layout Rules and Limits](layout-rules.md).

How the library adds to discord.py (subclasses, builders, wrappers, patterns, and inputs) is set out in
[Extension Strategies](../../contribute/extension-strategies.md).
