# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The Remember login and Sandbox switches.

Split out of :mod:`nadare.gui.game_view`; the code is unchanged.
"""

from __future__ import annotations

import html

from ...core import externalpatch, gamefacts, patchspecs
from ...core.gamefacts import SandboxFacts
from .. import i18n
from .shared import (
    _EXTERNAL_LOCK_TIP,
    _LANGUAGE_TIP,
    _PATCH_TIP,
    _PATCH_UPDATE_TIP,
    _SANDBOX_TIP,
)


class SwitchesMixin:
    """Mixin for :class:`GameView`; see the module text."""

    def set_account_controls(self, supported: bool) -> None:
        """Show account controls only for backends that log in."""
        self.login.setVisible(supported)
        self.logout.setVisible(supported)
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
        self.sandbox_pill.setVisible(bool(pill))

    def _apply_sandbox_lock(self) -> None:
        self._apply_sandbox()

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
    def set_external(self, tools: tuple, state: str = "none", *, active: str = "") -> None:
        """Show the Language row for the tools the backend offers, and what the install holds.

        ``state`` is the state of the tool ``active`` (default: the first tool); only one tool's
        edits are ever in the game at a time.
        """
        self._external_tools = tuple(tools)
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
                combo.addItem(label, f"{entry.tool_id}:{entry.language}")
            note = i18n.tr(externalpatch.COMMUNITY_NOTE)  # i18n: dynamic
            combo.setToolTip(_LANGUAGE_TIP + "\n\n" + note)
        if not self._external_tools:
            combo.blockSignals(False)
            return  # the tools are not known yet: choose nothing until they are
        holder = self._in_place_tool()
        choice = self._language_choice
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
                (t for t in externalpatch.TRANSLATIONS if t.default and t.tool_id in shorts), None
            )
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
                "✓ English from {tool} is in the game. Press Launch as usual.", tool=tool.short
            )
        return i18n.tr(
            "✓ Translated with {tool}. Press Launch as usual: {tool} does not need to be open. "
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
