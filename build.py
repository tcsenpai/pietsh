"""Build `pietsh`: a real Unix shell compiled into a Mondrian Piet painting.

Architecture:
- The Piet painting (`pietsh.png` / `pietsh_art.png`) owns the entire shell engine:
  REPL loop, prompt formatting, comment stripping, `$?` / `$#` / `$VAR` expansion,
  8-slot in-Piet variable table, tokenizer, 31-bit DJB2 command dispatch, and built-ins
  (`help`, `echo`, `pwd`, `cd`, `set`, `unset`, `vars`, `calc`, `hex`, `b64`, `sha256`,
  `time`, `rand`, `exit`/`quit`).
- Any non-builtin command (including pipes, globs, redirects, and interactive tools) is
  dispatched to the real OS via the PHB/1 host bridge (`pietlib.sys` + `pietlib.host`),
  returning the real exit code into Piet's `$?` register.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from pietlib import (
    Frame,
    Widget,
    add,
    alloc_zeros,
    array_set,
    buf_emit,
    buf_hash_djb2,
    buf_parse_int,
    buf_read_line,
    buf_scan_token,
    buf_skip_spaces,
    clamp,
    decorate_mondrian,
    div,
    dup,
    emit_base64_rem1,
    emit_base64_rem2,
    emit_base64_triple,
    emit_char,
    emit_hex_byte,
    emit_hex_u32,
    emit_newline,
    emit_str,
    empty_widget,
    eq,
    eq_const,
    finalize_program,
    frame_str_switch,
    gcd,
    gt,
    if_nonzero,
    is_ident,
    is_space,
    lt,
    lte,
    mod,
    mul,
    neq,
    not_,
    ops_widget,
    out_num,
    pop,
    pow_int,
    push_const,
    read_char,
    read_char_eof,
    repeat_loop,
    roll,
    seq,
    sha256_compress,
    sha256_emit_digest,
    sha256_init,
    stack_rows,
    sub,
    swap,
    switch_case,
    sys_cd,
    sys_exec,
    sys_getenv_request,
    sys_pwd_emit,
    sys_rand_request,
    sys_request_line,
    sys_setenv,
    sys_time,
    sys_unsetenv,
    while_loop,
    write_png,
)

LINE_CAP = 96
EXP_CAP = 96
KV_SLOTS = 8
KV_KEY_CAP = 12
KV_VAL_CAP = 24


def _append_exp_byte(f: Frame) -> Widget:
    """Pop `[byte]` and append to `exp[exp_len]` if `exp_len < EXP_CAP`."""
    # Stack on entry: [byte] (delta=1 above f)
    return seq(
        f.get("exp_len", delta=1),
        push_const(EXP_CAP),
        lt(),
        if_nonzero(
            seq(
                f.get("exp_len", delta=1),
                swap(),
                f.array_set("exp", delta=0),
                f.get("exp_len"),
                push_const(1),
                add(),
                f.set("exp_len"),
            ),
            pop(),
        ),
    )


def _append_exp_int(f: Frame, val_w: Widget) -> Widget:
    """Format signed integer pushed by `val_w` as decimal ASCII and append to `exp`."""
    # Use scratch slots tmp (working number), tmp2 (digit count)
    handle_neg = seq(
        f.get("tmp"),
        push_const(0),
        lt(),
        if_nonzero(
            seq(
                push_const(ord("-")),
                _append_exp_byte(f),
                push_const(0),
                f.get("tmp", delta=1),
                sub(),
                f.set("tmp"),
            ),
            empty_widget(),
        ),
    )
    # Handle zero specially, else extract digits onto stack then pop into exp
    handle_zero = seq(
        push_const(ord("0")),
        _append_exp_byte(f),
    )
    # Push digits onto stack (keeping count in tmp2), then pop them in reverse into exp!
    # Wait: pushing unknown count of digits onto stack changes stack depth!
    # Instead, format using a power-of-10 divisor `tmp2` (10^k) -> constant stack depth!
    # Find largest power of 10 <= tmp (works for any non-negative int up to 10^9):
    find_pow = seq(
        push_const(1),
        f.set("tmp2"),
        f.while_loop(
            lambda fr: seq(
                fr.get("tmp2"),
                push_const(10),
                mul(),
                fr.get("tmp", delta=1),
                lte(),
            ),
            lambda fr: seq(
                fr.get("tmp2"),
                push_const(10),
                mul(),
                fr.set("tmp2"),
            ),
        ),
    )
    emit_digits = f.while_loop(
        lambda fr: seq(fr.get("tmp2"), push_const(0), gt()),
        lambda fr: seq(
            fr.get("tmp"),
            fr.get("tmp2", delta=1),
            div(),
            push_const(48),
            add(),
            _append_exp_byte(fr),
            fr.get("tmp"),
            fr.get("tmp2", delta=1),
            mod(),
            fr.set("tmp"),
            fr.get("tmp2"),
            push_const(10),
            div(),
            fr.set("tmp2"),
        ),
    )
    handle_pos = seq(find_pow, emit_digits)
    return seq(
        val_w,
        f.set("tmp"),
        handle_neg,
        f.get("tmp"),
        if_nonzero(handle_pos, handle_zero),
    )


def _find_kv_slot(f: Frame, hash_slot: str) -> Widget:
    """Search `kv_hash[0..KV_SLOTS-1]` for `hash_slot`; sets `slot` to index or `-1`."""
    return seq(
        push_const(-1),
        f.set("slot"),
        push_const(0),
        f.set("tmp"),
        f.while_loop(
            lambda fr: seq(
                fr.get("tmp"),
                push_const(KV_SLOTS),
                lt(),
                fr.get("slot", delta=1),
                push_const(-1),
                eq(),
                mul(),
            ),
            lambda fr: seq(
                fr.get("tmp"),
                fr.array_get("kv_hash"),
                fr.get(hash_slot, delta=1),
                eq(),
                if_nonzero(
                    seq(fr.get("tmp"), fr.set("slot")),
                    empty_widget(),
                ),
                fr.get("tmp"),
                push_const(1),
                add(),
                fr.set("tmp"),
            ),
        ),
    )


def _build_expander(f: Frame) -> Widget:
    """Expand comments (`#`), `$?`, `$#`, and `$VAR` from `line[0..line_len)` into `exp`."""
    # Expand $VAR where line[kstart..src_i) is identifier
    scan_ident = seq(
        f.get("src_i"),
        f.set("kstart"),
        f.while_loop(
            lambda fr: seq(
                fr.get("src_i"),
                fr.get("line_len", delta=1),
                lt(),
                if_nonzero(
                    seq(fr.get("src_i"), fr.array_get("line"), is_ident()),
                    push_const(0),
                ),
            ),
            lambda fr: seq(
                fr.get("src_i"),
                push_const(1),
                add(),
                fr.set("src_i"),
            ),
        ),
        f.get("src_i"),
        f.get("kstart", delta=1),
        sub(),
        f.set("klen"),
    )

    # Copy kv_vals[slot*KV_VAL_CAP .. +kv_vlen[slot]] into exp
    copy_kv_val = seq(
        f.get("slot"),
        f.array_get("kv_vlen"),
        f.set("tmp2"),  # vlen
        f.get("slot"),
        push_const(KV_VAL_CAP),
        mul(),
        f.set("tmp3"),  # base offset
        push_const(0),
        f.set("tmp"),   # i
        f.while_loop(
            lambda fr: seq(fr.get("tmp"), fr.get("tmp2", delta=1), lt()),
            lambda fr: seq(
                fr.get("tmp3"),
                fr.get("tmp", delta=1),
                add(),
                fr.array_get("kv_vals"),
                _append_exp_byte(fr),
                fr.get("tmp"),
                push_const(1),
                add(),
                fr.set("tmp"),
            ),
        ),
    )

    # Fallback: query real OS environment via SYS_GETENV and read until '\n' or EOF into exp
    query_os_env = seq(
        sys_getenv_request(buf_emit(f, "line", f.get("kstart"), f.get("klen", delta=1))),
        read_char_eof(),
        f.set("tmp"),
        f.while_loop(
            lambda fr: seq(
                fr.get("tmp"),
                push_const(-1),
                neq(),
                fr.get("tmp", delta=1),
                push_const(10),
                neq(),
                mul(),
            ),
            lambda fr: seq(
                fr.get("tmp"),
                _append_exp_byte(fr),
                read_char_eof(),
                fr.set("tmp"),
            ),
        ),
    )

    expand_var_ident = seq(
        scan_ident,
        buf_hash_djb2(f, "line", f.get("kstart"), f.get("klen", delta=1)),
        f.set("tmp3"),
        _find_kv_slot(f, "tmp3"),
        f.get("slot"),
        push_const(-1),
        neq(),
        if_nonzero(copy_kv_val, query_os_env),
    )

    # Handle '$' after advancing src_i past '$'
    handle_dollar_next = seq(
        f.get("src_i"),
        f.array_get("line"),
        f.set("tmp"),
        # $? -> last_rc
        f.get("tmp"),
        eq_const(ord("?")),
        if_nonzero(
            seq(
                f.get("src_i"),
                push_const(1),
                add(),
                f.set("src_i"),
                _append_exp_int(f, f.get("last_rc")),
            ),
            # $# -> cmd_count
            seq(
                f.get("tmp"),
                eq_const(ord("#")),
                if_nonzero(
                    seq(
                        f.get("src_i"),
                        push_const(1),
                        add(),
                        f.set("src_i"),
                        _append_exp_int(f, f.get("cmd_count")),
                    ),
                    # $IDENT -> lookup KV or OS env
                    seq(
                        f.get("tmp"),
                        is_ident(),
                        if_nonzero(
                            expand_var_ident,
                            seq(push_const(ord("$")), _append_exp_byte(f)),
                        ),
                    ),
                ),
            ),
        ),
    )

    handle_dollar = seq(
        f.get("src_i"),
        push_const(1),
        add(),
        f.set("src_i"),
        f.get("src_i"),
        f.get("line_len", delta=1),
        lt(),
        if_nonzero(
            handle_dollar_next,
            seq(push_const(ord("$")), _append_exp_byte(f)),
        ),
    )

    # Comment check: '#' at start of line or preceded by space/tab ends line
    is_comment_here = seq(
        f.get("src_i"),
        not_(),
        if_nonzero(
            push_const(1),
            seq(
                f.get("src_i"),
                push_const(1),
                sub(),
                f.array_get("line"),
                is_space(),
            ),
        ),
    )

    handle_normal = seq(
        f.get("tmp"),
        eq_const(ord("#")),
        if_nonzero(
            seq(
                is_comment_here,
                if_nonzero(
                    seq(f.get("line_len"), f.set("src_i")),
                    seq(
                        f.get("tmp"),
                        _append_exp_byte(f),
                        f.get("src_i"),
                        push_const(1),
                        add(),
                        f.set("src_i"),
                    ),
                ),
            ),
            seq(
                f.get("tmp"),
                _append_exp_byte(f),
                f.get("src_i"),
                push_const(1),
                add(),
                f.set("src_i"),
            ),
        ),
    )

    return seq(
        push_const(0),
        f.set("exp_len"),
        push_const(0),
        f.set("src_i"),
        f.while_loop(
            lambda fr: seq(fr.get("src_i"), fr.get("line_len", delta=1), lt()),
            lambda fr: seq(
                fr.get("src_i"),
                fr.array_get("line"),
                fr.set("tmp"),
                fr.get("tmp"),
                eq_const(ord("$")),
                if_nonzero(handle_dollar, handle_normal),
            ),
        ),
    )


def _builtin_vars(f: Frame) -> Widget:
    """List all active variables stored in Piet's stack KV table."""
    emit_slot = seq(
        # key
        f.get("slot"),
        push_const(KV_KEY_CAP),
        mul(),
        f.set("tmp2"),
        f.get("slot"),
        f.array_get("kv_klen"),
        f.set("tmp3"),
        buf_emit(f, "kv_keys", f.get("tmp2"), f.get("tmp3", delta=1)),
        emit_char("="),
        # val
        f.get("slot"),
        push_const(KV_VAL_CAP),
        mul(),
        f.set("tmp2"),
        f.get("slot"),
        f.array_get("kv_vlen"),
        f.set("tmp3"),
        buf_emit(f, "kv_vals", f.get("tmp2"), f.get("tmp3", delta=1)),
        emit_newline(),
    )
    return seq(
        push_const(0),
        f.set("slot"),
        f.while_loop(
            lambda fr: seq(fr.get("slot"), push_const(KV_SLOTS), lt()),
            lambda fr: seq(
                fr.get("slot"),
                fr.array_get("kv_hash"),
                if_nonzero(emit_slot, empty_widget()),
                fr.get("slot"),
                push_const(1),
                add(),
                fr.set("slot"),
            ),
        ),
        push_const(0),
        f.set("last_rc"),
    )


def _builtin_set(f: Frame) -> Widget:
    """`set [KEY [VALUE...]]`: store variable in Piet KV table and sync to host env."""
    # Scan key token from exp[pos..exp_len)
    scan_kv = seq(
        buf_scan_token(f, "exp", "pos", "exp_len", "kstart", "klen"),
        buf_skip_spaces(f, "exp", "pos", "exp_len"),
        f.get("pos"),
        f.set("vstart"),
        f.get("exp_len"),
        f.get("pos", delta=1),
        sub(),
        f.set("vlen"),
    )

    # Clamp klen <= KV_KEY_CAP, vlen <= KV_VAL_CAP
    clamp_lens = seq(
        f.get("klen"),
        push_const(0),
        push_const(KV_KEY_CAP),
        clamp(),
        f.set("klen"),
        f.get("vlen"),
        push_const(0),
        push_const(KV_VAL_CAP),
        clamp(),
        f.set("vlen"),
    )

    # Find matching slot, else first empty slot (hash == 0), else slot 0
    find_empty = seq(
        push_const(0),
        f.set("tmp2"),
        _find_kv_slot(f, "tmp2"),
        f.get("slot"),
        push_const(-1),
        eq(),
        if_nonzero(seq(push_const(0), f.set("slot")), empty_widget()),
    )

    store_kv = stack_rows(
        [
            seq(
                clamp_lens,
                buf_hash_djb2(f, "exp", f.get("kstart"), f.get("klen", delta=1)),
                f.set("tmp3"),  # key_hash
                _find_kv_slot(f, "tmp3"),
                f.get("slot"),
                push_const(-1),
                eq(),
                if_nonzero(find_empty, empty_widget()),
            ),
            seq(
                # Store hash, klen, vlen
                f.get("slot"),
                f.get("tmp3", delta=1),
                f.array_set("kv_hash"),
                f.get("slot"),
                f.get("klen", delta=1),
                f.array_set("kv_klen"),
                f.get("slot"),
                f.get("vlen", delta=1),
                f.array_set("kv_vlen"),
            ),
            seq(
                # Copy key bytes into kv_keys[slot*KV_KEY_CAP + i]
                f.get("slot"),
                push_const(KV_KEY_CAP),
                mul(),
                f.set("tmp2"),
                push_const(0),
                f.set("tmp"),
                f.while_loop(
                    lambda fr: seq(fr.get("tmp"), fr.get("klen", delta=1), lt()),
                    lambda fr: seq(
                        fr.get("tmp2"),
                        fr.get("tmp", delta=1),
                        add(),
                        fr.get("kstart", delta=1),
                        fr.get("tmp", delta=2),
                        add(),
                        fr.array_get("exp", delta=1),
                        fr.array_set("kv_keys"),
                        fr.get("tmp"),
                        push_const(1),
                        add(),
                        fr.set("tmp"),
                    ),
                ),
            ),
            seq(
                # Copy val bytes into kv_vals[slot*KV_VAL_CAP + i]
                f.get("slot"),
                push_const(KV_VAL_CAP),
                mul(),
                f.set("tmp2"),
                push_const(0),
                f.set("tmp"),
                f.while_loop(
                    lambda fr: seq(fr.get("tmp"), fr.get("vlen", delta=1), lt()),
                    lambda fr: seq(
                        fr.get("tmp2"),
                        fr.get("tmp", delta=1),
                        add(),
                        fr.get("vstart", delta=1),
                        fr.get("tmp", delta=2),
                        add(),
                        fr.array_get("exp", delta=1),
                        fr.array_set("kv_vals"),
                        fr.get("tmp"),
                        push_const(1),
                        add(),
                        fr.set("tmp"),
                    ),
                ),
            ),
            seq(
                # Sync to host OS environment so child OS processes see the variable
                sys_setenv(
                    buf_emit(f, "exp", f.get("kstart"), f.get("klen", delta=1)),
                    buf_emit(f, "exp", f.get("vstart"), f.get("vlen", delta=1)),
                ),
                f.set("last_rc"),
            ),
        ]
    )

    return seq(
        scan_kv,
        f.get("klen"),
        if_nonzero(store_kv, _builtin_vars(f)),
    )


def _builtin_unset(f: Frame) -> Widget:
    """`unset KEY`: remove variable from Piet KV table and host OS environment."""
    do_unset = seq(
        buf_hash_djb2(f, "exp", f.get("kstart"), f.get("klen", delta=1)),
        f.set("tmp3"),
        _find_kv_slot(f, "tmp3"),
        f.get("slot"),
        push_const(-1),
        neq(),
        if_nonzero(
            seq(f.get("slot"), push_const(0), f.array_set("kv_hash")),
            empty_widget(),
        ),
        sys_unsetenv(buf_emit(f, "exp", f.get("kstart"), f.get("klen", delta=1))),
        f.set("last_rc"),
    )
    return seq(
        buf_scan_token(f, "exp", "pos", "exp_len", "kstart", "klen"),
        f.get("klen"),
        if_nonzero(
            do_unset,
            seq(emit_str("usage: unset KEY\n"), push_const(1), f.set("last_rc")),
        ),
    )


def _builtin_calc(f: Frame) -> Widget:
    """`calc A OP B`: in-Piet integer math (+, -, *, /, %, g=gcd, ^=pow)."""
    # tmp = A, tmp2 = op_char, tmp3 = B
    safe_div = seq(
        f.get("tmp3"),
        if_nonzero(
            seq(f.get("tmp"), f.get("tmp3", delta=1), div(), out_num(), emit_newline(), push_const(0), f.set("last_rc")),
            seq(emit_str("calc: div by zero\n"), push_const(1), f.set("last_rc")),
        ),
    )
    safe_mod = seq(
        f.get("tmp3"),
        if_nonzero(
            seq(f.get("tmp"), f.get("tmp3", delta=1), mod(), out_num(), emit_newline(), push_const(0), f.set("last_rc")),
            seq(emit_str("calc: mod by zero\n"), push_const(1), f.set("last_rc")),
        ),
    )
    op_dispatch = f.switch_case(
        [
            (ord("+"), lambda fr: seq(fr.get("tmp"), fr.get("tmp3", delta=1), add(), out_num(), emit_newline(), push_const(0), fr.set("last_rc"))),
            (ord("-"), lambda fr: seq(fr.get("tmp"), fr.get("tmp3", delta=1), sub(), out_num(), emit_newline(), push_const(0), fr.set("last_rc"))),
            (ord("*"), lambda fr: seq(fr.get("tmp"), fr.get("tmp3", delta=1), mul(), out_num(), emit_newline(), push_const(0), fr.set("last_rc"))),
            (ord("/"), lambda fr: safe_div),
            (ord("%"), lambda fr: safe_mod),
            (ord("g"), lambda fr: seq(fr.get("tmp"), fr.get("tmp3", delta=1), gcd(), out_num(), emit_newline(), push_const(0), fr.set("last_rc"))),
            (ord("^"), lambda fr: seq(fr.get("tmp"), fr.get("tmp3", delta=1), pow_int(), out_num(), emit_newline(), push_const(0), fr.set("last_rc"))),
        ],
        default_fn=lambda fr: seq(emit_str("usage: calc A (+|-|*|/|%|g|^) B\n"), push_const(1), fr.set("last_rc")),
    )
    return seq(
        buf_parse_int(f, "exp", "pos", "exp_len"),
        f.set("tmp"),
        buf_scan_token(f, "exp", "pos", "exp_len", "kstart", "klen"),
        f.get("klen"),
        if_nonzero(
            seq(
                f.get("kstart"),
                f.array_get("exp"),
                f.set("tmp2"),
                buf_parse_int(f, "exp", "pos", "exp_len"),
                f.set("tmp3"),
                f.get("tmp2"),
                op_dispatch,
            ),
            seq(emit_str("usage: calc A (+|-|*|/|%|g|^) B\n"), push_const(1), f.set("last_rc")),
        ),
    )


def _builtin_b64(f: Frame) -> Widget:
    """`b64 TEXT`: RFC 4648 Base64 encoding with '=' padding inside Piet."""
    # tmp = offset within args (0..alen)
    loop_triples = f.while_loop(
        lambda fr: seq(fr.get("tmp"), push_const(3), add(), fr.get("alen", delta=1), lte()),
        lambda fr: seq(
            fr.get("astart"), fr.get("tmp", delta=1), add(), fr.array_get("exp"),
            fr.get("astart", delta=1), fr.get("tmp", delta=2), add(), push_const(1), add(), fr.array_get("exp", delta=1),
            fr.get("astart", delta=2), fr.get("tmp", delta=3), add(), push_const(2), add(), fr.array_get("exp", delta=2),
            emit_base64_triple(),
            fr.get("tmp"),
            push_const(3),
            add(),
            fr.set("tmp"),
        ),
    )
    rem_dispatch = f.switch_case(
        [
            (
                1,
                lambda fr: seq(
                    fr.get("astart"), fr.get("tmp", delta=1), add(), fr.array_get("exp"),
                    emit_base64_rem1(),
                ),
            ),
            (
                2,
                lambda fr: seq(
                    fr.get("astart"), fr.get("tmp", delta=1), add(), fr.array_get("exp"),
                    fr.get("astart", delta=1), fr.get("tmp", delta=2), add(), push_const(1), add(), fr.array_get("exp", delta=1),
                    emit_base64_rem2(),
                ),
            ),
        ],
        default_fn=lambda fr: empty_widget(),
    )
    return seq(
        push_const(0),
        f.set("tmp"),
        loop_triples,
        f.get("alen"),
        f.get("tmp", delta=1),
        sub(),
        rem_dispatch,
        emit_newline(),
        push_const(0),
        f.set("last_rc"),
    )


def _builtin_sha256(f: Frame) -> Widget:
    """`sha256 TEXT`: FIPS 180-4 SHA-256 (padded inside Piet, up to 55 bytes)."""
    # Clamp alen to 0..55 into tmp2
    # Allocate 64 zero bytes ABOVE frame (delta=64), fill from exp[astart..+tmp2],
    # write 0x80 at tmp2, write (tmp2*8)>>8 at 62 and (tmp2*8)&255 at 63,
    # pack 16 big-endian 32-bit words, run sha256_init + sha256_compress + sha256_emit_digest!
    copy_step = seq(
        # Stack: [H0..H7 (8), b0..b63 (64)] -> delta=72 above f
        f.get("tmp", delta=72),
        f.get("astart", delta=73),
        f.get("tmp", delta=74),
        add(),
        f.array_get("exp", delta=73),
        array_set(64),
        f.get("tmp", delta=72),
        push_const(1),
        add(),
        f.set("tmp", delta=72),
    )
    copy_loop = while_loop(
        seq(f.get("tmp", delta=72), f.get("tmp2", delta=73), lt()),
        copy_step,
    )
    write_pad = seq(
        # b[tmp2] = 0x80
        f.get("tmp2", delta=72),
        push_const(0x80),
        array_set(64),
        # b[62] = (tmp2 * 8) // 256
        push_const(62),
        f.get("tmp2", delta=73),
        push_const(8),
        mul(),
        push_const(256),
        div(),
        array_set(64),
        # b[63] = (tmp2 * 8) % 256
        push_const(63),
        f.get("tmp2", delta=73),
        push_const(8),
        mul(),
        push_const(256),
        mod(),
        array_set(64),
    )
    pack_16_words: list[Widget] = []
    for k in range(16):
        d = 64 - 3 * k
        pack_16_words.append(
            seq(
                roll(d, -1),
                push_const(256), mul(),
                roll(d, -1), add(),
                push_const(256), mul(),
                roll(d - 1, -1), add(),
                push_const(256), mul(),
                roll(d - 2, -1), add(),
            )
        )

    return stack_rows(
        [
            seq(
                f.get("alen"),
                push_const(0),
                push_const(55),
                clamp(),
                f.set("tmp2"),
                push_const(0),
                f.set("tmp"),
                sha256_init(),
                alloc_zeros(64),
            ),
            copy_loop,
            write_pad,
            stack_rows([seq(*pack_16_words[i : i + 4]) for i in range(0, 16, 4)]),
            sha256_compress(),
            seq(sha256_emit_digest(), emit_newline(), push_const(0), f.set("last_rc")),
        ]
    )


def _builtin_rand(f: Frame) -> Widget:
    """`rand [N]`: request N (1..32, default 16) CSPRNG bytes via SYS_RAND and emit hex."""
    return seq(
        f.get("alen"),
        if_nonzero(
            seq(
                buf_parse_int(f, "exp", "pos", "exp_len"),
                push_const(1),
                push_const(32),
                clamp(),
            ),
            push_const(16),
        ),
        f.set("tmp"),
        sys_rand_request(f.get("tmp")),
        f.get("tmp"),
        repeat_loop(seq(read_char(), emit_hex_byte())),
        emit_newline(),
        push_const(0),
        f.set("last_rc"),
    )


def build_pietsh() -> Widget:
    f = Frame()
    setup = seq(
        f.alloc_array("line", LINE_CAP),
        f.alloc_array("exp", EXP_CAP),
        f.alloc_array("kv_hash", KV_SLOTS),
        f.alloc_array("kv_klen", KV_SLOTS),
        f.alloc_array("kv_keys", KV_SLOTS * KV_KEY_CAP),
        f.alloc_array("kv_vlen", KV_SLOTS),
        f.alloc_array("kv_vals", KV_SLOTS * KV_VAL_CAP),
        f.alloc_const("running", 1),
        f.alloc_const("last_rc", 0),
        f.alloc_const("cmd_count", 0),
        f.alloc_const("line_len", 0),
        f.alloc_const("eof", 0),
        f.alloc_const("exp_len", 0),
        f.alloc_const("src_i", 0),
        f.alloc_const("pos", 0),
        f.alloc_const("cstart", 0),
        f.alloc_const("clen", 0),
        f.alloc_const("astart", 0),
        f.alloc_const("alen", 0),
        f.alloc_const("kstart", 0),
        f.alloc_const("klen", 0),
        f.alloc_const("vstart", 0),
        f.alloc_const("vlen", 0),
        f.alloc_const("slot", 0),
        f.alloc_const("tmp", 0),
        f.alloc_const("tmp2", 0),
        f.alloc_const("tmp3", 0),
    )

    prompt = seq(
        emit_str("pietsh:"),
        sys_pwd_emit(),
        f.get("last_rc"),
        if_nonzero(
            seq(emit_str(" ["), f.get("last_rc"), out_num(), emit_char("]")),
            empty_widget(),
        ),
        emit_str("$ "),
    )

    help_lines = [
        "pietsh built-ins (running inside a Piet painting):\n",
        "  echo TEXT          print expanded text ($VAR, $?, $#)\n",
        "  cd [DIR] | pwd     change / print working directory\n",
        "  set K V | unset K  manage Piet + OS env variables (vars lists all)\n",
        "  calc A OP B        in-Piet math: + - * / % g(gcd) ^(pow)\n",
        "  sha256 TEXT        in-Piet FIPS 180-4 SHA-256 (<=55 bytes)\n",
        "  b64 TEXT | hex N   in-Piet Base64 encode / u32 hex\n",
        "  time | rand [N]    host epoch seconds / N OS CSPRNG hex bytes\n",
        "  help | exit        this message / quit (or Ctrl-D)\n",
        "  <any command>      executed on the real OS via PHB/1 host bridge\n",
    ]
    help_widget = stack_rows([emit_str(line) for line in help_lines])

    # Order cases widest-first so right-nested switch_case minimizes total canvas width
    dispatch = frame_str_switch(
        f,
        {
            "sha256": _builtin_sha256,
            "calc": _builtin_calc,
            "set": _builtin_set,
            "unset": _builtin_unset,
            "b64": _builtin_b64,
            "rand": _builtin_rand,
            "help": lambda fr: seq(help_widget, push_const(0), fr.set("last_rc")),
            "vars": _builtin_vars,
            "hex": lambda fr: seq(
                buf_parse_int(fr, "exp", "pos", "exp_len"),
                emit_hex_u32(),
                emit_newline(),
                push_const(0),
                fr.set("last_rc"),
            ),
            "cd": lambda fr: seq(
                sys_cd(buf_emit(fr, "exp", fr.get("astart"), fr.get("alen", delta=1))),
                fr.set("last_rc"),
            ),
            "echo": lambda fr: seq(
                buf_emit(fr, "exp", fr.get("astart"), fr.get("alen", delta=1)),
                emit_newline(),
                push_const(0),
                fr.set("last_rc"),
            ),
            "pwd": lambda fr: seq(sys_pwd_emit(), emit_newline(), push_const(0), fr.set("last_rc")),
            "time": lambda fr: seq(sys_time(), out_num(), emit_newline(), push_const(0), fr.set("last_rc")),
            "exit": lambda fr: seq(push_const(0), fr.set("running"), push_const(0), fr.set("last_rc"), emit_str("bye!\n")),
            "quit": lambda fr: seq(push_const(0), fr.set("running"), push_const(0), fr.set("last_rc"), emit_str("bye!\n")),
        },
        default_fn=lambda fr: seq(
            sys_exec(buf_emit(fr, "exp", push_const(0), fr.get("exp_len", delta=1))),
            fr.set("last_rc"),
        ),
    )

    # Trim trailing spaces/tabs from exp (e.g., before inline `# comment`)
    trim_exp_end = f.while_loop(
        lambda fr: seq(
            fr.get("exp_len"),
            push_const(0),
            gt(),
            if_nonzero(
                seq(fr.get("exp_len"), push_const(1), sub(), fr.array_get("exp"), is_space()),
                push_const(0),
            ),
        ),
        lambda fr: seq(fr.get("exp_len"), push_const(1), sub(), fr.set("exp_len")),
    )

    # Detect shell metacharacters (|, >, <, ;, &) so pipelines/redirects route to OS exec
    check_shell_meta = seq(
        push_const(0),
        f.set("tmp"),   # scan index
        push_const(0),
        f.set("tmp2"),  # has_meta flag
        f.while_loop(
            lambda fr: seq(
                fr.get("tmp"),
                fr.get("exp_len", delta=1),
                lt(),
                fr.get("tmp2", delta=1),
                not_(),
                mul(),
            ),
            lambda fr: seq(
                fr.get("tmp"),
                fr.array_get("exp"),
                dup(), eq_const(ord("|")),
                swap(), dup(), eq_const(ord(">")),
                swap(), dup(), eq_const(ord("<")),
                swap(), dup(), eq_const(ord(";")),
                swap(), eq_const(ord("&")),
                add(), add(), add(), add(),
                if_nonzero(seq(push_const(1), fr.set("tmp2")), empty_widget()),
                fr.get("tmp"),
                push_const(1),
                add(),
                fr.set("tmp"),
            ),
        ),
    )

    run_line = stack_rows(
        [
            _build_expander(f),
            trim_exp_end,
            seq(
                push_const(0),
                f.set("pos"),
                buf_scan_token(f, "exp", "pos", "exp_len", "cstart", "clen"),
            ),
            seq(
                f.get("clen"),
                if_nonzero(
                    stack_rows(
                        [
                            seq(
                                f.get("cmd_count"),
                                push_const(1),
                                add(),
                                f.set("cmd_count"),
                                buf_skip_spaces(f, "exp", "pos", "exp_len"),
                                f.get("pos"),
                                f.set("astart"),
                                f.get("exp_len"),
                                f.get("pos", delta=1),
                                sub(),
                                f.set("alen"),
                            ),
                            check_shell_meta,
                            seq(
                                f.get("tmp2"),
                                if_nonzero(
                                    seq(
                                        sys_exec(buf_emit(f, "exp", push_const(0), f.get("exp_len", delta=1))),
                                        f.set("last_rc"),
                                    ),
                                    seq(
                                        buf_hash_djb2(f, "exp", f.get("cstart"), f.get("clen", delta=1)),
                                        dispatch,
                                    ),
                                ),
                            ),
                        ]
                    ),
                    empty_widget(),
                ),
            ),
        ]
    )

    repl_body = stack_rows(
        [
            seq(prompt, sys_request_line()),
            buf_read_line(f, "line", "line_len", "eof"),
            seq(
                f.get("eof"),
                if_nonzero(
                    seq(push_const(0), f.set("running"), emit_str("bye!\n")),
                    run_line,
                ),
            ),
        ]
    )

    repl = f.while_loop(lambda fr: fr.get("running"), lambda fr: repl_body)
    return stack_rows([setup, repl, f.cleanup()])


def main() -> None:
    out_dir = Path(__file__).resolve().parent
    t0 = time.monotonic()
    widget = build_pietsh()
    grid = finalize_program(widget)
    raw_path = out_dir / "pietsh.png"
    write_png(grid, str(raw_path), codel_size=1)
    t1 = time.monotonic()
    print(f"Built {raw_path.name}: {len(grid[0])}x{len(grid)} codels ({os.path.getsize(raw_path):,} B) in {t1 - t0:.2f}s")

    art_grid = decorate_mondrian(
        grid,
        seed=42,
        palette="mondrian",
        min_cell=16,
        color_prob=0.58,
        max_regions=900,
    )
    art_path = out_dir / "pietsh_art.png"
    write_png(art_grid, str(art_path), codel_size=1)
    t2 = time.monotonic()
    print(f"Built {art_path.name}: {len(art_grid[0])}x{len(art_grid)} codels ({os.path.getsize(art_path):,} B) in {t2 - t1:.2f}s")


if __name__ == "__main__":
    main()
