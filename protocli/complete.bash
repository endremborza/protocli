# Bash completion for __PROTO_PROG__ and every alias onto it, printed by
# `__PROTO_PROG__ --bash-completion` for eval. Each TAB asks the tool for
# candidates with `--complete <words before the cursor>`; a lone
# __PROTO_FILES__ defers to readline's native pathname completion (~, /, $VAR,
# absolute/relative). The functions are the same for every protocli tool, so
# loading a second tool's script only redefines them.

_proto_complete() {
    _proto_reply "$1"
}

_proto_alias_complete() {
    local -a words
    _proto_alias_words "$1" words || return
    _proto_reply "${words[@]}"
}

# Registers alias completion for every alias expanding to one simple command
# that runs $1.
_proto_register_aliases() {
    local name
    local -a words
    for name in "${!BASH_ALIASES[@]}"; do
        if _proto_alias_words "$name" words && [[ ${words[0]} == "$1" ]]; then
            complete -F _proto_alias_complete "$name"
        fi
    done
}

# $1 = tool, rest = its leading argv; the typed words follow from COMP_WORDS,
# and the partial word under the cursor is filtered here.
_proto_reply() {
    local -a typed candidates
    local w
    # read without -r drops each escaping backslash, as the shell will: the
    # tool sees argv, not the escaped text completion inserted.
    for w in "${COMP_WORDS[@]:1:COMP_CWORD}"; do
        IFS= read w <<<"$w"
        typed+=("$w")
    done
    local cur=${typed[-1]}
    local IFS=$'\n'
    mapfile -t candidates < <("$1" --complete "${@:2}" "${typed[@]:0:${#typed[@]}-1}" 2>/dev/null)
    [[ ${#candidates[@]} -eq 0 ]] && return
    if [[ ${#candidates[@]} -eq 1 && "${candidates[0]}" == __PROTO_FILES__ ]]; then
        COMPREPLY=()
        compopt -o default -o filenames
        return
    fi
    COMPREPLY=()
    local c i
    for c in "${candidates[@]}"; do
        [[ "$c" == "$cur"* ]] && COMPREPLY+=("$c")
    done
    [[ ${#COMPREPLY[@]} -eq 0 ]] && return
    # Candidates quote themselves: -o filenames would append / to a name that
    # is also a local directory and list a/x and b/x both as x.
    for i in "${!COMPREPLY[@]}"; do
        printf -v 'COMPREPLY[i]' '%q' "${COMPREPLY[i]}"
    done
}

# Splits alias $1 into shell words in array $2, refusing anything that is not
# one simple command. Globbing is off so a literal * survives the split.
_proto_alias_words() {
    local expansion="${BASH_ALIASES[$1]}"
    [[ $expansion == *[';|&<>`'$'\n']* || $expansion == *'$('* ]] && return 1
    local -
    set -f
    eval "$2=($expansion)" 2>/dev/null
}

complete -F _proto_complete __PROTO_PROG__
_proto_register_aliases __PROTO_PROG__
