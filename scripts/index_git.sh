#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
#
# Git helpers for refresh_index.sh (sourced). A generated commit whose push failed stays
# local; a plain `pull --ff-only` would then fail on every later run. Rebasing keeps it.

# Bring the checkout up to date; keep unpushed generated commits on top.
# A generated commit that conflicts with origin (another node published the same file) used to
# abort here on every later run, forever (audit 11-30 P14 F4). It is generated output, so it is
# set aside under refs/nadare-dropped/ (nothing is lost) and the checkout follows origin; the
# run regenerates it. A pull that fails without a conflict (network) still fails.
INDEX_SET_ASIDE=0
index_pull() {
    local index="$1" merge apply up head ref
    INDEX_SET_ASIDE=0
    git -C "$index" pull --rebase --autostash --quiet && return 0
    merge="$(git -C "$index" rev-parse --git-path rebase-merge)"
    apply="$(git -C "$index" rev-parse --git-path rebase-apply)"
    [[ "$merge" = /* ]] || merge="$index/$merge"
    [[ "$apply" = /* ]] || apply="$index/$apply"
    if [[ ! -d "$merge" && ! -d "$apply" ]]; then
        return 1
    fi
    git -C "$index" rebase --abort >/dev/null 2>&1 || return 1
    up="$(git -C "$index" rev-parse -q --verify '@{upstream}')" || return 1
    head="$(git -C "$index" rev-parse HEAD)" || return 1
    ref="refs/nadare-dropped/$(date -u +%Y%m%dT%H%M%SZ)-${head:0:12}"
    git -C "$index" update-ref "$ref" "$head" || return 1
    git -C "$index" reset --hard --quiet "$up" || return 1
    INDEX_SET_ASIDE=1
    echo "index: a local generated commit conflicted with origin; kept as $ref, now at origin" >&2
    return 0
}

# Push HEAD; if the remote moved meanwhile, rebase once and try again. A run whose commit had
# to be set aside published nothing, so it fails (the heartbeat sees it); the next run is clean.
index_push() {
    local index="$1"
    git -C "$index" push --quiet origin HEAD && return 0
    index_pull "$index" || return 1
    [[ "$INDEX_SET_ASIDE" = 0 ]] || return 1
    git -C "$index" push --quiet origin HEAD
}

# Push generated commits an earlier run could not push. A run with nothing new to publish used to
# report healthy while its last commit was still only local. No upstream or nothing ahead is fine.
index_push_pending() {
    local index="$1" ahead
    ahead="$(git -C "$index" rev-list --count '@{u}..HEAD' 2>/dev/null)" || return 0
    [[ "${ahead:-0}" -gt 0 ]] || return 0
    index_push "$index"
}
