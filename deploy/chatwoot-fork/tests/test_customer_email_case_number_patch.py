"""Fork patch 0123: the case number in customer emails (R7).

Both files are pristine upstream (no earlier patch touches them), so the old
and new text are rebuilt from the patch alone: the view's diff is generated
with a large context so its one hunk covers the whole 11-line file; the
mailer's new methods are lifted from the hunk's context and added lines. The
Ruby checks need only a bare `ruby` and `erb` (no Rails) and skip when they
are absent.
"""
import re
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

import pytest

FORK = Path(__file__).resolve().parent.parent
DEPLOY = FORK.parent
PATCHES = FORK / "patches"
P0123 = PATCHES / "0123-customer-email-case-number.patch"
COMPOSE = DEPLOY / "docker-compose.tenant.yml"
EXAMPLE_ENV = DEPLOY / "tenants" / "example.env"
MAILER = "app/mailers/conversation_reply_mailer.rb"
VIEW = "app/views/mailers/conversation_reply_mailer/email_reply.html.erb"
RUBY = shutil.which("ruby")
ERB = shutil.which("erb")
needs_ruby = pytest.mark.skipif(RUBY is None, reason="ruby not installed")
needs_erb = pytest.mark.skipif(RUBY is None or ERB is None, reason="ruby/erb not installed")

# Three lines, not one: a tag-only line is trimmed by Rails' Erubi, so with the
# flag off nothing at all is emitted (a one-line `<% if %><p>..</p><% end %>`
# would still leave a trailing newline, and "flag off = byte-identical").
FOOTER_LINES = [
    "<% if ENV.fetch('CUSTOMER_EMAIL_CASE_FOOTER_ENABLED', 'false') == 'true' %>",
    "<p>Your case number is #<%= @conversation.display_id %>. Reply to this email to continue.</p>",
    "<% end %>",
]


def _patch() -> str:
    return P0123.read_text()


def _section(path: str) -> str:
    text = _patch()
    start = text.index(f"diff --git a/{path} b/{path}")
    nxt = text.find("\ndiff --git ", start + 1)
    return text[start : nxt if nxt != -1 else len(text)]


def _body(path: str) -> list[str]:
    return [
        ln
        for ln in _section(path).splitlines()
        if ln[:1] in (" ", "+", "-") and not ln.startswith(("+++", "---"))
    ]


def _old_new(path: str) -> tuple[str, str]:
    body = _body(path)
    old = "".join(ln[1:] + "\n" for ln in body if ln[:1] in (" ", "-"))
    new = "".join(ln[1:] + "\n" for ln in body if ln[:1] in (" ", "+"))
    return old, new


# --- static shape ----------------------------------------------------------


def test_patch_header():
    head = _patch().split("\ndiff --git ", 1)[0]
    assert head.startswith("From: Proton CRM <noreply@proton.local>\n")
    assert "\nSubject: [PATCH] " in head


def test_patch_touches_only_the_two_files():
    files = sorted(
        ln.split(" b/", 1)[1] for ln in _patch().splitlines() if ln.startswith("diff --git ")
    )
    assert files == sorted([MAILER, VIEW])
    assert "new file mode" not in _patch()


def test_one_changed_line_in_the_mailer():
    """Upstream's subject logic keeps its body under a new name: no upstream
    line is rewritten, so the old body stays context. (git shows the rename
    as an inserted block ending in `def upstream_mail_subject` when the body
    is untouched; either rendering leaves at most the one `def` line changed.)"""
    body = _body(MAILER)
    removed = [ln for ln in body if ln.startswith("-")]
    assert removed in ([], ["-  def mail_subject"])
    added = [ln[1:] for ln in body if ln.startswith("+")]
    assert added.count("  def upstream_mail_subject") + [
        ln[1:] for ln in body if ln.startswith(" ")
    ].count("  def upstream_mail_subject") == 1
    _, new = _old_new(MAILER)
    assert new.count("  def mail_subject\n") == 1
    assert new.count("  def upstream_mail_subject\n") == 1
    # the upstream body is intact, in order, under the new name
    tail = new.split("  def upstream_mail_subject\n", 1)[1]
    assert tail.startswith(
        "    subject = @conversation.additional_attributes['mail_subject']\n"
        "    return \"[##{@conversation.display_id}] #{I18n.t('conversations.reply.email_subject')}\" if subject.nil?\n"
    )


def test_view_hunk_covers_the_whole_file():
    body = _body(VIEW)
    assert len([ln for ln in _section(VIEW).splitlines() if ln.startswith("@@")]) == 1
    old, new = _old_new(VIEW)
    assert old.count("\n") == 11
    assert [ln for ln in body if ln.startswith("-")] == []
    assert new == old + "".join(ln + "\n" for ln in FOOTER_LINES)
    assert _section(VIEW).count("@@ -1,11 +1,14 @@") == 1


def test_footer_text_and_flag():
    added = [ln[1:] for ln in _body(VIEW) if ln.startswith("+")]
    assert added == FOOTER_LINES
    line = "\n".join(added)
    assert "ENV.fetch('CUSTOMER_EMAIL_CASE_FOOTER_ENABLED', 'false') == 'true'" in line
    assert "Your case number is #<%= @conversation.display_id %>. Reply to this email to continue." in line
    for forbidden in ("html_safe", "raw(", "<%=="):
        assert forbidden not in line
    # nothing else the patch adds is HTML-unsafe either
    for ln in _patch().splitlines():
        if ln.startswith("+") and not ln.startswith("+++"):
            assert "html_safe" not in ln and "raw(" not in ln and "<%==" not in ln, ln


@needs_erb
def test_view_compiles(tmp_path):
    _, new = _old_new(VIEW)
    path = tmp_path / "email_reply.html.erb"
    path.write_text(new)
    compiled = subprocess.run([ERB, "-x", "-T", "-", str(path)], capture_output=True, text=True)
    assert compiled.returncode == 0, compiled.stderr
    checked = subprocess.run([RUBY, "-c"], input=compiled.stdout, capture_output=True, text=True)
    assert checked.stdout.strip() == "Syntax OK", checked.stderr


_RENDER_HARNESS = textwrap.dedent(
    """
    require 'erb'
    require 'ostruct'
    # The few ActiveSupport methods the view calls.
    class Object; def present?; !(respond_to?(:empty?) ? empty? : !self); end; end
    class String; def html_safe; self; end; end
    class View
      def initialize(display_id, large)
        @message = OpenStruct.new(content_attributes: {}, content: 'hi', outgoing_content: 'Thanks for waiting.')
        @conversation = OpenStruct.new(display_id: display_id)
        @large_attachments = large
      end
      def render(src)
        # Rails' Erubi drops the newline after a line that holds only a
        # `<% ... %>` tag (not `<%= %>`); mimic that before rendering.
        ERB.new(src.gsub(/^[ \\t]*(<%(?!=)[^%]*%>)[ \\t]*\\n/, '\\\\1')).result(binding)
      end
    end
    src = File.read(ARGV[0])
    print View.new(335, nil).render(src)
    """
)


@needs_ruby
@pytest.mark.parametrize("flag", [None, "false", "true"])
def test_view_renders_old_output_unless_the_flag_is_on(tmp_path, flag):
    old, new = _old_new(VIEW)
    (tmp_path / "old.erb").write_text(old)
    (tmp_path / "new.erb").write_text(new)
    (tmp_path / "h.rb").write_text(_RENDER_HARNESS)
    env = {"PATH": "/usr/bin:/bin", "LANG": "C"}
    if flag is not None:
        env["CUSTOMER_EMAIL_CASE_FOOTER_ENABLED"] = flag

    def render(name):
        r = subprocess.run(
            [RUBY, str(tmp_path / "h.rb"), str(tmp_path / name)],
            capture_output=True,
            text=True,
            env=env,
        )
        assert r.returncode == 0, r.stderr
        return r.stdout

    before, after = render("old.erb"), render("new.erb")
    if flag == "true":
        assert after == before + "<p>Your case number is #335. Reply to this email to continue.</p>\n"
    else:
        assert after == before


_SUBJECT_HARNESS = """
require 'ostruct'
class Mailer
  attr_writer :upstream
  def initialize(inbox_email, display_id)
    @inbox = OpenStruct.new(email?: inbox_email)
    @conversation = OpenStruct.new(display_id: display_id)
  end
  def upstream_mail_subject
    @upstream
  end
%s
end
cases = [
  ['Re: Brake noise', true, 335],
  ['Re: Brake noise', false, 335],
  ['[#335] New messages', true, 335],
  ['Re: Brake noise [Case #335]', true, 335],
  ['Brake noise', true, 335],
  ['Re: Brake noise [Case #12]', true, 335],
]
cases.each do |subject, email, id|
  m = Mailer.new(email, id)
  m.upstream = subject
  puts m.mail_subject
end
"""


def _lifted_mail_subject() -> str:
    _, new = _old_new(MAILER)
    start = new.index("  def mail_subject\n")
    end = new.index("  def upstream_mail_subject\n")
    return new[start:end].rstrip() + "\n"


@needs_ruby
@pytest.mark.parametrize(
    "flag, expected",
    [
        (
            None,
            [
                "Re: Brake noise",
                "Re: Brake noise",
                "[#335] New messages",
                "Re: Brake noise [Case #335]",
                "Brake noise",
                "Re: Brake noise [Case #12]",
            ],
        ),
        (
            "false",
            [
                "Re: Brake noise",
                "Re: Brake noise",
                "[#335] New messages",
                "Re: Brake noise [Case #335]",
                "Brake noise",
                "Re: Brake noise [Case #12]",
            ],
        ),
        (
            "true",
            [
                "Re: Brake noise [Case #335]",  # flag on + Email inbox
                "Re: Brake noise",  # flag on, not an Email inbox: unchanged
                "[#335] New messages",  # upstream's own tag: unchanged
                "Re: Brake noise [Case #335]",  # already tagged: not twice
                "Brake noise [Case #335]",
                "Re: Brake noise [Case #12] [Case #335]",
            ],
        ),
    ],
)
def test_subject_logic(tmp_path, flag, expected):
    (tmp_path / "s.rb").write_text(_SUBJECT_HARNESS % _lifted_mail_subject())
    env = {"PATH": "/usr/bin:/bin", "LANG": "C"}
    if flag is not None:
        env["CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED"] = flag
    r = subprocess.run([RUBY, str(tmp_path / "s.rb")], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == expected


@needs_ruby
def test_mailer_new_methods_parse(tmp_path):
    _, new = _old_new(MAILER)
    start = new.index("  # Fork patch 0123")
    end = new.index("  def upstream_mail_subject\n")
    (tmp_path / "m.rb").write_text("class M\n" + new[start:end] + "end\n")
    r = subprocess.run([RUBY, "-c", str(tmp_path / "m.rb")], capture_output=True, text=True)
    assert r.stdout.strip() == "Syntax OK", r.stderr


def test_subject_predicate_is_the_inbox_email_predicate():
    """`@inbox.email?` is Inbox#email? (channel_type == 'Channel::Email'),
    checked in the v4.15.1 reference checkout when it is on this machine."""
    inbox = Path("/Users/yudaadipratama/Archive/chatwoot-fork-work/chatwoot/app/models/inbox.rb")
    if not inbox.exists():
        pytest.skip("Chatwoot reference checkout not available")
    src = inbox.read_text()
    assert re.search(r"def email\?\n\s+channel_type == 'Channel::Email'\n\s+end", src)
    assert "@inbox.email?" in _patch()


def test_compose_and_example_env_document_both_flags():
    compose = COMPOSE.read_text()
    block = compose.split("x-chatwoot-env: &chatwoot-env", 1)[1]
    block = re.split(r"\n\S", block, maxsplit=1)[0].splitlines()
    for name in ("CUSTOMER_EMAIL_CASE_FOOTER_ENABLED", "CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED"):
        assert f"  {name}: ${{{name}:-false}}" in block, name
    env = EXAMPLE_ENV.read_text()
    for name in ("CUSTOMER_EMAIL_CASE_FOOTER_ENABLED", "CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED"):
        assert re.search(rf"^{name}=false$", env, flags=re.M), name
    i = env.index("CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED=false")
    comment = env[max(0, i - 700) : i]
    assert "Gmail" in comment and "Outlook" in comment
