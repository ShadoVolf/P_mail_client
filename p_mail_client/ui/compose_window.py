"""Compose window model: writing a message or a reply (plan.md, step 8).

``ComposeDraft`` is the editable state of the compose dialog (sender,
recipient, subject, body). ``reply_draft`` fills the fields from an
incoming message: the recipient becomes its sender and the subject
gets a single ``Re:`` prefix (never duplicated). ``validate_draft``
reports missing fields with readable messages.

The model part is free of DearPyGui (tests/test_message_view.py);
the thin ``ComposeWindow`` rendering class imports dearpygui lazily
and is bound to the main window by step 6.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence

REPLY_PREFIX = "Re:"


@dataclass
class ComposeDraft:
    """The editable fields of the compose dialog."""

    sender: str = ""
    recipient: str = ""
    subject: str = ""
    body: str = ""


def reply_subject(subject: str) -> str:
    """Subject of a reply: one ``Re:`` prefix, never duplicated.

    An already prefixed subject ("Re: ...", any letter case) is kept
    as is, so repeated replies do not pile up prefixes.
    """
    text = subject.strip()
    if not text:
        return REPLY_PREFIX
    if text.lower().startswith(REPLY_PREFIX.lower()):
        return text
    return f"{REPLY_PREFIX} {text}"


def reply_draft(message: Mapping[str, Any], sender: str) -> ComposeDraft:
    """Prefill a reply to ``message`` sent from the given mailbox.

    The recipient is the sender of the original message, the subject
    is the original subject with a single ``Re:`` prefix.
    """
    return ComposeDraft(
        sender=str(sender or ""),
        recipient=str(message.get("from_", "") or ""),
        subject=reply_subject(str(message.get("subject", "") or "")),
        body="",
    )


def validate_draft(draft: ComposeDraft) -> list[str]:
    """Readable errors of the draft; empty list when it can be sent."""
    errors: list[str] = []
    if not draft.sender.strip():
        errors.append("не указан отправитель (ящик)")
    if not draft.recipient.strip():
        errors.append("не указан получатель")
    return errors


def sender_options(mailboxes: Sequence[Any]) -> list[str]:
    """The "From" choices of the compose dialog: configured mailboxes."""
    return [str(getattr(mb, "login", str(mb))) for mb in mailboxes]


@dataclass(frozen=True)
class ComposeActions:
    """Controller callbacks of the compose dialog.

    ``send`` submits the draft over SMTP (the application controller
    of steps 6/9 wires it to smtp_client.send_message); ``log`` is
    optional and reports the sent reply to the reply log.
    """

    send: Callable[[str, str, str, str], Any]
    log: Optional[Callable[[str, str, str, bool, str], Any]] = None


class ComposeModel:
    """Sends a draft through the controller actions."""

    def __init__(self, actions: ComposeActions) -> None:
        self._actions = actions

    def send(self, draft: ComposeDraft) -> Any:
        """Validate and submit the draft; returns the send result.

        ValueError (with all readable problems listed) is raised when
        the draft is not complete; the send result itself is whatever
        the controller returns (a SendResult in the application).
        """
        errors = validate_draft(draft)
        if errors:
            raise ValueError("; ".join(errors))
        result = self._actions.send(
            draft.sender.strip(),
            draft.recipient.strip(),
            draft.subject,
            draft.body,
        )
        if self._actions.log is not None:
            self._actions.log(
                draft.sender.strip(), draft.recipient.strip(), draft.subject,
                True, str(result),
            )
        return result


# -- rendering (DearPyGui, lazy import; bound by step 6) -------------------


class ComposeWindow:
    """Modal dialog for writing a message or a reply (thin GUI layer)."""

    #: Caption of the addressee picker placed next to the "Кому" field.
    RECIPIENT_PICKER_LABEL = "адресат..."

    def __init__(
        self,
        model: ComposeModel,
        *,
        senders: Sequence[str],
        recipients: Optional[Sequence[str]] = None,
        rect: tuple[int, int, int, int] = (0, 0, 620, 420),
    ) -> None:
        self._model = model
        self._senders = list(senders)
        self._recipients = [str(r) for r in (recipients or []) if str(r).strip()]
        self._rect = rect
        self._tag = "compose_window"

    def show(self, draft: ComposeDraft) -> None:
        """Open the dialog prefilled with the given draft."""
        import dearpygui.dearpygui as dpg  # lazy: the model works without dpg
        from p_mail_client.ui import layout, theme

        self._draft = draft
        if dpg.does_item_exist(self._tag):
            dpg.delete_item(self._tag)
        clamped = layout.clamp_rect(layout.Rect(*self._rect))
        x, y, w, h = clamped.x, clamped.y, clamped.width, clamped.height
        to_tag = f"{self._tag}_to"
        with dpg.window(
            tag=self._tag,
            label="Новое письмо",
            modal=True,
            no_collapse=True,
            pos=(x, y),
            width=w,
            height=h,
            no_close=False,
        ):
            theme.section("Параметры письма")
            theme.field(
                "От",
                lambda p: dpg.add_combo(
                    items=self._senders or [draft.sender],
                    default_value=draft.sender or (self._senders[0] if self._senders else ""),
                    width=-1,
                    tag=f"{self._tag}_from",
                    parent=p,
                ),
                label_width=84,
            )
            theme.field(
                "Кому",
                lambda p: self._build_recipient_row(dpg, p, to_tag),
                label_width=84,
            )
            theme.field(
                "Тема",
                lambda p: dpg.add_input_text(
                    default_value=draft.subject,
                    width=-1,
                    tag=f"{self._tag}_subject",
                    parent=p,
                ),
                label_width=84,
            )
            dpg.add_spacer(height=2)
            dpg.add_input_text(
                default_value=draft.body,
                multiline=True,
                height=-76,
                width=-1,
                tag=f"{self._tag}_body",
            )
            dpg.add_text("", tag=f"{self._tag}_error", color=theme.BAD)
            with dpg.group(horizontal=True):
                send_btn = dpg.add_button(
                    label="Отправить",
                    width=130,
                    callback=self._on_send,
                )
                theme.bind(send_btn, theme.ACCENT_BUTTON_THEME)
                cancel_btn = dpg.add_button(
                    label="Отмена",
                    width=100,
                    callback=lambda: dpg.configure_item(self._tag, show=False),
                )
                theme.bind(cancel_btn, theme.NOT_USE_BUTTON_THEME)

    def _build_recipient_row(self, dpg, parent: int | str, to_tag: str) -> None:
        """'Кому' input plus the addressee picker of configured mailboxes."""
        from p_mail_client.ui import theme

        with dpg.group(horizontal=True, parent=parent):
            if self._recipients:
                # negative width = fill the row minus the picker width,
                # so both widgets stay inside the dialog at any size
                dpg.add_input_text(
                    default_value=self._draft.recipient,
                    width=-168,
                    tag=to_tag,
                )
                picker = dpg.add_combo(
                    items=self._recipients,
                    default_value=self.RECIPIENT_PICKER_LABEL,
                    width=160,
                    callback=lambda _s, value: dpg.set_value(to_tag, str(value)),
                )
                theme.bind(picker, theme.NOT_USE_BUTTON_THEME)
            else:
                dpg.add_input_text(
                    default_value=self._draft.recipient,
                    width=-1,
                    tag=to_tag,
                )

    def _on_send(self) -> None:
        import dearpygui.dearpygui as dpg  # lazy

        draft = ComposeDraft(
            sender=dpg.get_value(f"{self._tag}_from"),
            recipient=dpg.get_value(f"{self._tag}_to"),
            subject=dpg.get_value(f"{self._tag}_subject"),
            body=dpg.get_value(f"{self._tag}_body"),
        )
        try:
            self._model.send(draft)
        except ValueError as e:
            dpg.set_value(f"{self._tag}_error", str(e))
            return
        dpg.set_value(f"{self._tag}_error", "письмо отправлено")
        dpg.configure_item(self._tag, show=False)
