import re
import typing as t
from uuid import uuid4

from jinja2.exceptions import TemplateSyntaxError
from jinja2.ext import Extension
from jinja2.filters import do_forceescape

from .utils import ARGS_PREFIX, logger


RENDER_CMD = "catalog.irender"

BLOCK_CALL = '{% call(_slot="") [CMD]("[TAG]", [ARGS_PREFIX]=[ARGS_PREFIX][ATTRS]) -%}[CONTENT]{%- endcall %}'
BLOCK_CALL = BLOCK_CALL.replace("[CMD]", RENDER_CMD).replace("[ARGS_PREFIX]", ARGS_PREFIX)

INLINE_CALL = '{{ [CMD]("[TAG]", [ARGS_PREFIX]=[ARGS_PREFIX][ATTRS]) }}'
INLINE_CALL = INLINE_CALL.replace("[CMD]", RENDER_CMD).replace("[ARGS_PREFIX]", ARGS_PREFIX)

re_raw = r"\{%-?\s*raw\s*-?%\}.+?\{%-?\s*endraw\s*-?%\}"
RX_RAW = re.compile(re_raw, re.DOTALL)

re_tag_prefix = r"([0-9A-Za-z\._-]+\:)?"
re_tag_path = r"([0-9A-Za-z_-]+\.)*[A-Z][0-9A-Za-z_-]*"
re_tag_name = rf"{re_tag_prefix}{re_tag_path}"
RX_TAG_NAME = re.compile(rf"<(?P<tag>{re_tag_name})(\s|\n|/|>)")

re_attr_name = r""
re_equal = r""
re_attr = r"""
(?P<name>[a-zA-Z@:$_][a-zA-Z@:$_0-9-.]*)
(?:
    \s*=\s*
    (?P<value>".*?"|'.*?'|\{\{.*?\}\})
)?
(?:\s+|/|"|$)
"""
RX_ATTR = re.compile(re_attr, re.VERBOSE | re.DOTALL)

# A quoted string, with backslash escapes
re_string = r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'"""

# Atomic groups, so an unclosed tag with many of these inside fails fast
re_expr = rf"(?>\{{\{{(?:{re_string}|[^\"'])*?\}}\}})"
re_statement = rf"(?>\{{%(?:{re_string}|[^\"'])*?%\}})"
re_comment = r"(?>\{\#.*?\#\})"
re_opening_tag = (
    rf"<{re_tag_name}(?=[\s/>]|\{{\#)"
    rf"(?:{re_string}|{re_expr}|{re_comment}|(?!\{{\{{|\{{\#)[^\"'>])*>"
)
RX_COMMENT = re.compile(
    rf"(?P<comment>{re_comment})|{re_expr}|{re_statement}|(?P<tag>{re_opening_tag})",
    re.DOTALL,
)
RX_TAG_COMMENT = re.compile(
    rf"(?P<comment>{re_comment})|{re_string}|{re_expr}", re.DOTALL
)

# The placeholder of a hidden block. It ends with the number of newlines hidden.
RX_HIDDEN = re.compile(r"--(?:RAW|COMMENT)-[0-9a-f]{32}-(?P<newlines>[0-9]+)--")


def count_newlines(source: str) -> int:
    """Count the newlines in the source, including those in the hidden blocks."""
    hidden = sum(int(m.group("newlines")) for m in RX_HIDDEN.finditer(source))
    return source.count("\n") + hidden


class JinjaX(Extension):
    _name: str | None = None
    _filename: str | None = None

    def preprocess(
        self,
        source: str,
        name: t.Optional[str] = None,
        filename: t.Optional[str] = None,
    ) -> str:
        # Local, because this extension is shared by every thread
        hidden: dict[str, str] = {}
        self._name = name
        self._filename = filename
        source = self.replace_raw_blocks(source, hidden)
        source = self.replace_comments(source, hidden)
        source = self.process_tags(source)
        source = self.restore_blocks(source, hidden)
        return source

    def replace_raw_blocks(self, source: str, hidden: dict[str, str]) -> str:
        while True:
            match = RX_RAW.search(source)
            if not match:
                break
            start, end = match.span(0)
            repl = self._replace_raw_block(match, hidden)
            source = f"{source[:start]}{repl}{source[end:]}"

        return source

    def _replace_raw_block(self, match: re.Match, hidden: dict[str, str]) -> str:
        newlines = count_newlines(match.group(0))
        uid = f"--RAW-{uuid4().hex}-{newlines}--"
        hidden[uid] = do_forceescape(match.group(0))
        return uid

    def replace_comments(self, source: str, hidden: dict[str, str]) -> str:
        """Hide the Jinja comments, so the tags inside them are not processed.

        A comment opener inside a string, an expression, or a statement does not
        start a comment, so those are matched too, and left as they are.

        The comments between the attributes of a component are removed instead,
        because the opening tag is not kept in the final source.
        """
        def remove(match: re.Match) -> str:
            if not match.group("comment"):
                return match.group(0)
            return " " + "\n" * count_newlines(match.group(0))

        def replace(match: re.Match) -> str:
            if match.group("tag"):
                return RX_TAG_COMMENT.sub(remove, match.group(0))
            if not match.group("comment"):
                return match.group(0)
            newlines = count_newlines(match.group(0))
            uid = f"--COMMENT-{uuid4().hex}-{newlines}--"
            hidden[uid] = match.group(0)
            return uid

        return RX_COMMENT.sub(replace, source)

    def restore_blocks(self, source: str, hidden: dict[str, str]) -> str:
        # In reverse order, because a comment can contain a raw block
        for uid, code in reversed(hidden.items()):
            source = source.replace(uid, code)
        return source

    def process_tags(self, source: str) -> str:
        while True:
            match = RX_TAG_NAME.search(source)
            if not match:
                break
            source = self.replace_tag(source, match)
        return source

    def replace_tag(self, source: str, match: re.Match) -> str:
        start, curr = match.span(0)

        tag = match.group("tag")
        attrs, end = self._parse_opening_tag(source, start=curr - 1)
        if end == -1:
            raise TemplateSyntaxError(
                message=f"Syntax error `{tag}`",
                lineno=count_newlines(source[:start]) + 1,
                name=self._name,
                filename=self._filename
            )

        newlines = source[start:end].count("\n")
        inline = source[end - 2:end] == "/>"
        if inline:
            content = ""
        else:
            close_tag = f"</{tag}>"
            index = source.find(close_tag, end, None)
            if index == -1:
                raise TemplateSyntaxError(
                    message=f"Unclosed component {tag}",
                    lineno=count_newlines(source[:start]) + 1,
                    name=self._name,
                    filename=self._filename
                )
            content = source[end:index]
            end = index + len(close_tag)

        attrs_list = self._parse_attrs(attrs)
        repl = self._build_call(tag, attrs_list, content, newlines)

        return f"{source[:start]}{repl}{source[end:]}"

    def _parse_opening_tag(self, source: str, start: int) -> tuple[str, int]:
        eof = len(source)
        in_single_quotes = in_double_quotes = in_braces = False   # dentro de '…'  /  "…"
        i = start
        end = -1

        while i < eof:
            ch = source[i]
            ch2 = source[i:i + 2]
            # print(ch, ch2, in_single_quotes, in_double_quotes, in_braces)

            # Detecta {{ … }} sólo cuando NO estamos dentro de comillas
            if not in_single_quotes and not in_double_quotes:
                if ch2 == "{{":
                    if in_braces:
                        # Unmatched braces!
                        break
                    in_braces = True
                    i += 2
                    continue

                if ch2 == "}}":
                    if not in_braces:
                        # Unmatched braces!
                        break
                    in_braces = False
                    i += 2
                    continue

            if (in_single_quotes or in_double_quotes) and ch2 in (r'\"', r"\'"):
                i += 2
                continue

            if ch == "'" and not in_double_quotes:
                in_single_quotes = not in_single_quotes
                i += 1
                continue

            if ch == '"' and not in_single_quotes:
                in_double_quotes = not in_double_quotes
                i += 1
                continue

            # Fin de la etiqueta: ‘>’ fuera de comillas y fuera de {{ … }}
            if ch == ">" and not (in_single_quotes or in_double_quotes or in_braces):
                end = i + 1
                break

            i += 1

        attrs = source[start:end].strip().removesuffix("/>").removesuffix(">")
        return attrs, end

    def _parse_attrs(self, attrs: str) -> list[tuple[str, str]]:
        attrs = attrs.replace("\n", " ").strip()
        if not attrs:
            return []
        return RX_ATTR.findall(attrs)

    def _build_call(
        self,
        tag: str,
        attrs_list: list[tuple[str, str]],
        content: str = "",
        newlines: int = 0,
    ) -> str:
        logger.debug(f"{tag} {attrs_list} {'inline' if not content else ''}")
        attrs = []
        for name, value in attrs_list:
            name = name.strip().replace("-", "_")
            value = value.strip()

            if not value:
                name = name.lstrip(":")
                attrs.append(f'"{name}"=True')
            else:
                # vue-like syntax
                if (
                    name[0] == ":"
                    and value[0] in ("\"'")
                    and value[-1] in ("\"'")
                ):
                    value = value[1:-1].strip()

                # double curly braces syntax
                if value[:2] == "{{" and value[-2:] == "}}":
                    value = value[2:-2].strip()

                name = name.lstrip(":")
                attrs.append(f'"{name}"={value}')

        str_attrs = "**{" + ", ".join([a.replace("=", ":", 1) for a in attrs]) + "}"
        if str_attrs:
            str_attrs = f", {str_attrs}"
        # Use as many lines as the opening tag, so the line numbers in the errors
        # after it are right
        str_attrs += "\n" * newlines

        if not content:
            call = INLINE_CALL.replace("[TAG]", tag).replace("[ATTRS]", str_attrs)
        else:
            call = (
                BLOCK_CALL.replace("[TAG]", tag)
                .replace("[ATTRS]", str_attrs)
                .replace("[CONTENT]", content)
            )
        return call
