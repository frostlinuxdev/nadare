# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The Remember login and Sandbox switches.

Split out of :mod:`nadare.gui.game_view`; the code is unchanged.
"""

from __future__ import annotations

import html
from typing import Any

from PyQt6.QtCore import Qt

from ...core import externalpatch, gamefacts, graphicsapi, patchspecs
from ...core.backends import Option
from ...core.config import as_bool, profile_value
from ...core.gamefacts import SandboxFacts
from .. import i18n
from ..controls import ToggleSwitch
from .shared import (
    _EXTERNAL_LOCK_TIP,
    _LANGUAGE_TIP,
    _PATCH_TIP,
    _PATCH_UPDATE_TIP,
    _SANDBOX_TIP,
)


def _off_reasons(view: Any) -> dict[str, str]:
    """The tools the index turned off and why (#2060); none when the state was never set.

    A view, or a stand-in for one, that never received the index's off-switch still offers
    its tools rather than failing.
    """
    off = getattr(view, "_external_off", None)
    return off if isinstance(off, dict) else {}


class SwitchesMixin:
    """Mixin for :class:`GameView`; see the module text."""

    def set_account_controls(self, supported: bool) -> None:
        """Offer Log in and Log out only for backends that log in."""
        self._account_supported = bool(supported)
        self._refresh_actions()

    def set_remember(self, supported: bool, checked: bool) -> None:
        """Show Remember me (page + QR card) for backends that support it."""
        for box in (self.remember, self.qr_frame.remember):
            box.blockSignals(True)
            box.setVisible(bool(supported))
            box.setChecked(bool(checked))
            box.blockSignals(False)

    def _on_remember_clicked(self, checked: bool) -> None:
        # Keep the page and QR-card boxes in step, then tell the window.
        for box in (self.remember, self.qr_frame.remember):
            box.blockSignals(True)
            box.setChecked(bool(checked))
            box.blockSignals(False)
        self.remember_toggled.emit(bool(checked))

    def set_sandbox(
        self,
        supported: bool,
        checked: bool,
        blocked: str = "",
        *,
        ready: bool = True,
        locked: str = "",
    ) -> None:
        """Show the Sandbox switch for games that offer it; ``blocked`` greys it out with why.

        ``ready`` is False when no bubblewrap exists here: the switch keeps the choice, the pill
        does not claim protection the next launch cannot give. ``locked`` greys the switch out
        while the Sandbox still runs (a game that requires it).
        """
        self.sandbox.blockSignals(True)
        self.sandbox.setVisible(bool(supported))
        self.sandbox.setChecked(bool(checked))
        self._sandbox_supported = bool(supported)
        self._sandbox_blocked = blocked
        self._sandbox_locked = locked
        self._sandbox_ready = bool(ready)
        self.sandbox.blockSignals(False)
        self._apply_sandbox()

    def _sandbox_facts(self) -> SandboxFacts:
        return SandboxFacts(
            supported=self._sandbox_supported,
            chosen=self.sandbox.isChecked(),
            # A game already running when the page opened counts too (final round).
            running=self._busy_op == "launch"
            or gamefacts.is_running(self._status),
            active=self._sandbox_active,
            blocked=self._sandbox_blocked,
            ready=self._sandbox_ready,
            locked=getattr(self, "_sandbox_locked", ""),
        )

    def _apply_sandbox(self) -> None:
        """Draw the switch and the pill from the facts: the saved switch is not the running game."""
        facts = self._sandbox_facts()
        self.sandbox.setEnabled(facts.editable())
        self.sandbox.setToolTip(facts.tooltip(_SANDBOX_TIP))
        pill = facts.pill()
        self.sandbox_pill.setText(pill or "SANDBOX")
        # The switch below already says on or off: the line is for what it cannot show, a
        # running game whose Sandbox differs from the switch.
        self.sandbox_pill.setVisible(bool(pill) and (pill != "SANDBOX" or not facts.chosen))

    def _apply_sandbox_lock(self) -> None:
        self._apply_sandbox()
        self._apply_launch_options_lock()

    def set_page_options(self, options: tuple[Option, ...], profile: dict[str, Any]) -> None:
        """Show only this game's switches. Refreshing them never emits a click."""
        keys = {option.key for option in options}
        for key in self.page_switches.keys() - keys:
            box = self.page_switches.pop(key)
            self.switch_row.removeWidget(box)
            box.hide()
            box.deleteLater()
        for option in options:
            key = option.key
            if key not in self.page_switches:
                box = ToggleSwitch()
                box.clicked.connect(
                    lambda checked, key=key: self.page_option_toggled.emit(key, checked)
                )
                self.switch_row.addWidget(box)
                self.page_switches[key] = box
            box = self.page_switches[key]
            box.setText(i18n.tr(option.label))  # i18n: dynamic
            box.setToolTip(i18n.tr(option.help))  # i18n: dynamic
            value = profile_value(profile, key)
            box.setChecked(bool(as_bool(value, default=bool(option.default))))
        for box in (self.graphics_box, self.language_box):  # the choices stay last
            self.switch_row.removeWidget(box)
            self.switch_row.addWidget(box)
        self._apply_launch_options_lock()

    # ---- the Graphics API choice (#2219) ------------------------------------------------
    def set_graphics_api(self, choices: tuple[tuple[str, str], ...], value: str) -> None:
        """Show the choice for a game marked for it; ``choices`` as ``graphicsapi.choices``.

        Empty ``choices`` hides the row. A saved value the game no longer offers shows as the
        recommended first choice.
        """
        combo = self.graphics_combo
        combo.blockSignals(True)
        combo.clear()
        for label, data in choices:
            combo.addItem(label, data)  # as Settings shows them
        index = combo.findData(value)
        combo.setCurrentIndex(index if index >= 0 else 0)
        combo.blockSignals(False)
        shown = bool(choices)
        combo.setVisible(shown)
        self.graphics_label.setVisible(shown)
        self.graphics_box.setVisible(shown)
        self._apply_launch_options_lock()

    def _apply_launch_options_lock(self) -> None:
        """Locked while the game runs: it was started with the old switch."""
        if not hasattr(self, "graphics_combo"):
            return
        running = self._busy_op == "launch" or gamefacts.is_running(self._status)
        for box in self.page_switches.values():
            box.setEnabled(not running)
        self.graphics_combo.setEnabled(not running)
        self.graphics_combo.setToolTip(
            "The game is running: stop the game to change the graphics API."
            if running
            else graphicsapi.help_text(str(self._profile_data.get("backend") or ""))
        )

    def _on_graphics_index_changed(self, index: int) -> None:
        value = self.graphics_combo.itemData(index)
        if value is not None:
            self.graphics_api_chosen.emit(str(value))

    def _on_sandbox_clicked(self, checked: bool) -> None:
        self._apply_sandbox()
        self.sandbox_toggled.emit(bool(checked))

    # ---- the English patch switch (#1866) --------------------------------------------
    def set_patch(
        self, applied: bool, *, outdated: bool = False, note: str = "", paused: str = ""
    ) -> None:
        """Tick the switch when the patched files are in the install (the window reads them).

        ``note`` says why the patch is not active (the game moved to another build, #1894);
        Update is hidden then, since no newer copy for the old build can help. ``paused``: the
        overlay is not offered now (#2054); the switch shows only to turn an applied copy off.
        """
        self._patch_paused = paused
        self._patch_applied = bool(applied)
        self._patch_outdated = bool(applied and outdated and not note)
        self._patch_note = note
        self._apply_patch_switch()
        if hasattr(self, "language_combo"):
            self._fill_languages()  # an overlay that is on: the row offers to replace it
            self._apply_external_row()

    def _apply_patch_switch(self) -> None:
        """Shown for an installed game with a declared overlay; locked while busy or running."""
        status = self._status
        offered = bool(patchspecs.SPECS.get(str(self._profile_data.get("backend") or "")))
        installed = status is not None and status.state in ("installed", "update_available")
        # A pin made for another build cannot go on (#2022 parked): hide it unless its files are
        # still recorded, so the page offers only routes that work. Recorded: kept to turn off.
        wrong_build = bool(getattr(self, "_patch_note", "")) and not self._patch_applied
        # A retired overlay (KiboTL, #2054) has no switch where the Language row shows: an
        # applied copy shows in the row, and any choice there takes it out.
        row = bool(getattr(self, "_external_tools", ()))
        paused = bool(getattr(self, "_patch_paused", "")) and (not self._patch_applied or row)
        shown = offered and installed and not wrong_build and not paused
        self.patch_switch.setVisible(shown)
        running = gamefacts.is_running(status)
        enabled = not running and self._busy_op is None
        if running:
            tip = "The game is running: close it to turn the English patch on or off."
            update_tip = "The game is running: close it to update the English patch."
        elif self._busy_op is not None:
            tip = "Wait for the current task to finish."
            update_tip = tip
        else:
            tip = _PATCH_TIP
            update_tip = _PATCH_UPDATE_TIP
        if self._external_state in ("applied", "partial"):
            # The third-party tool's files are in place; core refuses to stack the patch.
            enabled = False
            if not running and self._busy_op is None:
                tip = _EXTERNAL_LOCK_TIP
                lock = self._external_tool()
                if lock is not None:
                    tip = f"{lock.short}'s edits are in place. {lock.undo_hint} first."
        self.patch_switch.setEnabled(enabled)
        self.patch_switch.setToolTip(tip)
        self.patch_switch.blockSignals(True)
        self.patch_switch.setChecked(self._patch_applied)
        self.patch_switch.blockSignals(False)
        self.patch_update_btn.setVisible(shown and self._patch_applied and self._patch_outdated)
        self.patch_update_btn.setEnabled(enabled)
        self.patch_update_btn.setToolTip(update_tip)
        note = getattr(self, "_patch_note", "")
        self.patch_note.setText(note)
        self.patch_note.setVisible(shown and bool(note))

    def _on_patch_clicked(self, checked: bool) -> None:
        self.patch_toggled.emit(self._profile, bool(checked))

    def _on_patch_update_clicked(self) -> None:
        self.patch_update_requested.emit(self._profile)

    # ---- the Language row: third-party patchers (#2054) ---------------------------------
    def set_external(
        self,
        tools: tuple,
        state: str = "none",
        *,
        active: str = "",
        disabled: dict[str, str] | None = None,
    ) -> None:
        """Show the Language row for the tools the backend offers, and what the install holds.

        ``state`` is the state of the tool ``active`` (default: the first tool); only one tool's
        edits are ever in the game at a time. ``disabled`` maps a tool the index turned off to
        its reason (#2060): its entries are greyed out and the reason is shown; Restore
        Japanese stays available.
        """
        self._external_tools = tuple(tools)
        self._external_off = {
            tool.id: str((disabled or {})[tool.id])
            for tool in self._external_tools
            if tool.id in (disabled or {})
        }
        ids = [tool.id for tool in self._external_tools]
        self._external_active = active if active in ids else (ids[0] if ids else "")
        self._external_state = str(state) if self._external_tools else "none"
        self._fill_languages()
        self._apply_external_row()
        self._apply_patch_switch()  # the tool's edits lock the English patch switch

    def _external_tool(self):
        """The tool whose edits are (or were) in the game."""
        for tool in self._external_tools:
            if tool.id == self._external_active:
                return tool
        return None

    def _in_place_tool(self):
        return self._external_tool() if self._external_state in ("applied", "partial") else None

    def _fill_languages(self) -> None:
        combo = self.language_combo
        combo.blockSignals(True)
        combo.clear()
        if self._external_tools:
            combo.addItem(i18n.tr("Japanese (original)"), "ja")
            shorts = {tool.id: tool.short for tool in self._external_tools}
            for entry in externalpatch.TRANSLATIONS:
                if entry.tool_id not in shorts:
                    continue
                if entry.more_languages:
                    label = i18n.tr("{language} and other languages · {tool}",
                                    language=entry.language, tool=shorts[entry.tool_id])
                else:
                    label = f"{entry.language} · {shorts[entry.tool_id]}"
                if entry.default:
                    label += " " + i18n.tr("(recommended)")
                key = f"{entry.tool_id}:{entry.language}"
                reason = _off_reasons(self).get(entry.tool_id)
                if reason is not None:
                    label += " · " + i18n.tr("turned off")
                combo.addItem(label, key)
                if reason is not None:  # greyed out: it cannot be picked (#2060)
                    index = combo.count() - 1
                    item = combo.model().item(index)
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
                    combo.setItemData(
                        index,
                        f"<p>{html.escape(reason)}</p>" if reason else "",
                        Qt.ItemDataRole.ToolTipRole,
                    )
            note = i18n.tr(externalpatch.COMMUNITY_NOTE)  # i18n: dynamic
            combo.setToolTip(_LANGUAGE_TIP + "\n\n" + note)
        if not self._external_tools:
            combo.blockSignals(False)
            return  # the tools are not known yet: choose nothing until they are
        holder = self._in_place_tool()
        choice = self._language_choice
        if choice.split(":", 1)[0] in _off_reasons(self):
            choice = ""  # the index turned that tool off since it was picked (#2060)
        # What the game holds. A refill with the same holdings (a background refresh) keeps
        # the user's pick; new holdings show what is in the game now (#2059 review).
        holdings = (holder.id if holder else "", self._external_state, self._patch_applied)
        changed = holdings != getattr(self, "_language_holdings", None)
        self._language_holdings = holdings

        def first_of(tool_id: str) -> str:
            return next(
                (str(combo.itemData(i)) for i in range(combo.count())
                 if str(combo.itemData(i)).startswith(tool_id + ":")),
                "",
            )

        if holder is not None:
            if changed or not choice:
                if not choice.startswith(holder.id + ":"):
                    choice = first_of(holder.id)
        elif not choice:  # nothing in place: a pick of the user's stays as it is
            undone = self._external_tool() if self._external_state == "undone" else None
            default = next(
                (
                    t
                    for t in externalpatch.TRANSLATIONS
                    if t.default and t.tool_id in shorts and t.tool_id not in _off_reasons(self)
                ),
                None,
            )
            if undone is not None and undone.id in _off_reasons(self):
                undone = None  # it cannot be applied again while it is turned off
            if undone is not None:
                choice = first_of(undone.id)  # a game update undid it: offer it again
            elif default is not None:
                choice = f"{default.tool_id}:{default.language}"  # ready to press
            else:
                choice = "ja"
        self._language_choice = choice
        index = combo.findData(choice)
        combo.setCurrentIndex(index if index >= 0 else 0)
        combo.blockSignals(False)

    def _on_language_picked(self, _index: int = -1) -> None:
        self._language_choice = str(self.language_combo.currentData() or "")
        self._apply_external_row()

    def _language_action(self, choice: str) -> tuple[str, bool, str]:
        """``(button text, enabled, tooltip)`` for the picked entry, the game being idle."""
        holder = self._in_place_tool()
        kibotl = self._patch_applied and holder is None
        if choice == "ja":
            if kibotl:
                return i18n.tr("Restore Japanese"), True, i18n.tr(
                    "Removes the old KiboTL English patch and puts the original files back."
                )
            if holder is None and self._external_state == "undone":
                return i18n.tr("Keep Japanese"), True, i18n.tr(
                    "The game already shows Japanese. Nadare stops offering to apply the "
                    "translation again."
                )
            if holder is None:
                return i18n.tr("Apply"), False, i18n.tr("The game already shows Japanese.")
            if holder.headless:
                return i18n.tr("Restore Japanese"), True, i18n.tr(
                    "Runs {tool} without a window to put the original Japanese text back.",
                    tool=holder.short,
                )
            return i18n.tr("Open {tool}…", tool=holder.short), True, holder.undo_hint + "."
        tool_id = choice.split(":", 1)[0]
        tool = next((t for t in self._external_tools if t.id == tool_id), None)
        if tool is None:
            return i18n.tr("Apply"), False, ""
        reason = _off_reasons(self).get(tool.id)
        if reason is not None:  # the index turned it off (#2060); Japanese stays one pick away
            tip = i18n.tr(
                "{tool} is turned off for now: {reason}", tool=tool.short, reason=reason
            )
            return i18n.tr("Apply"), False, f"<p>{html.escape(tip)}</p>"
        first = (
            " " + i18n.tr("Nadare first removes the old KiboTL English patch.") if kibotl else ""
        )
        if holder is not None and holder.id != tool.id and not holder.headless:
            # One press: its own window opens for Restore Japanese first.
            first += " " + i18n.tr(
                "Nadare first opens {other}: choose Restore Japanese there and close it. "
                "Nadare then puts in the English from {tool}.",
                other=holder.short,
                tool=tool.short,
            )
        elif holder is not None and holder.id != tool.id:  # as the dialog says (b29 review)
            first += " " + i18n.tr(
                "Nadare first puts the Japanese text back from {other}.", other=holder.short
            )
        if not tool.headless:
            return i18n.tr("Open {tool}…", tool=tool.short), True, i18n.tr(
                "Runs {tool}, a program made by someone else, in its own window.",
                tool=tool.short,
            ) + first
        if holder is tool and self._external_state == "applied":
            return i18n.tr("Apply"), False, i18n.tr(
                "English from {tool} is in the game.", tool=tool.short
            )
        text = i18n.tr("Apply again") if holder is tool else i18n.tr("Apply")
        return text, True, i18n.tr(
            "Runs {tool}, a program made by someone else, without a window.", tool=tool.short
        ) + first

    def _apply_external_row(self) -> None:
        status = self._status
        installed = status is not None and status.state in ("installed", "update_available")
        shown = bool(self._external_tools) and installed
        running = gamefacts.is_running(status)
        idle = not running and self._busy_op is None
        text, enabled, tip = self._language_action(str(self.language_combo.currentData() or ""))
        if running:
            tip = i18n.tr("The game is running: close it to change its language.")
        elif self._busy_op is not None:
            tip = i18n.tr("Wait for the current task to finish.")
        for widget in (self.language_label, self.language_combo, self.external_btn):
            widget.setVisible(shown)
        self.language_box.setVisible(shown)
        self.language_combo.setEnabled(shown and idle)
        self.external_btn.setText(text)
        self.external_btn.setToolTip(tip)
        self.external_btn.setEnabled(shown and idle and enabled)
        tool = self._external_tool()
        line = _external_line(tool, self._external_state) if shown and tool is not None else ""
        if self._external_state == "undone" and self.language_combo.currentData() == "ja":
            line = ""  # Japanese chosen: nothing to apply again
        if shown and self._patch_applied and self._in_place_tool() is None:
            line = i18n.tr(
                "The old KiboTL English patch is in the game; Nadare no longer offers it. Pick "
                "a language and apply it: Nadare removes KiboTL first."
            )
        off = [
            i18n.tr("{tool} is turned off for now: {reason}", tool=t.short, reason=reason)
            for t in self._external_tools
            if (reason := _off_reasons(self).get(t.id)) is not None
        ]
        if shown and off:
            line = "\n".join([*([line] if line else []), *off])
        self.external_status.setText(line)
        self.external_status.setVisible(shown and bool(line))
        guide = next((t.guide_url for t in self._external_tools if t.guide_url), "")
        self.language_guide.setText(
            '<a href="{url}">{text}</a>'.format(
                url=html.escape(guide, quote=True),
                text=html.escape(i18n.tr("How choosing and switching a translation works")),
            )
            if guide
            else ""
        )
        self.language_guide.setVisible(shown and bool(guide))

    def _on_external_clicked(self) -> None:
        self.language_requested.emit(self._profile, str(self.language_combo.currentData() or ""))


def _external_line(tool, state: str) -> str:
    """The line under the row: what is in the game and whether to do anything (rc3)."""
    if state == "applied":
        if tool.headless:
            return i18n.tr(
                "✓ English from {tool} is in the game. Press Play as usual.", tool=tool.short
            )
        return i18n.tr(
            "✓ Translated with {tool}. Press Play as usual: {tool} does not need to be open. "
            "Open it again after a game update or to change the language.",
            tool=tool.short,
        )
    if state == "partial":
        # Usually a game update or a repair replaced some of its files: apply again.
        return getattr(tool, "partial_hint", "") or i18n.tr(
            "Partly changed by {tool}. {undo} to undo it.", tool=tool.short, undo=tool.undo_hint
        )
    if state == "undone":
        return i18n.tr(
            "The Japanese files are back (a game update or Repair). Pick your language and "
            "apply it again to translate the game."
        )
    return ""
