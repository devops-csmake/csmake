# <copyright>
# (c) Copyright 2026 Autumn Patterson
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU General
# Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
# </copyright>
"""Unit tests for ShellPassEnv.

ShellPassEnv runs a shell command through subprocess.Popen and then
recovers the environment the shell ended up with.  It does that by appending
a small python snippet (the "child side") to the user's command; the snippet
prints the environment after a separator line.  The parent side then splits
the combined output back into "what the user's script printed" and "the
environment".

These are unit tests: subprocess.Popen is replaced by a double that honours
the real API's type contract (bytes unless a text-mode argument was given,
None for streams that were not piped, returncode only set once communicate()
has run), and the child-side snippet is compiled and exec()ed in-process
against a patched os.environ and a captured sys.stdout.  No real shell is
ever started.
"""
import importlib
import io
import json
import os
import re
import subprocess
import unittest
from unittest import mock

import ShellPassEnv as ShellPassEnvModule
importlib.reload(ShellPassEnvModule)
from ShellPassEnv import ShellPassEnv

SEP = ShellPassEnv.ENV_SEP

# Pulls the python code out of a "python3 -c '...'" (or "python -c "..."")
# invocation in the command line handed to the shell.
_SNIPPET_RE = re.compile(r"""\bpython3? -c (["'])(.*?)\1""", re.DOTALL)


def _snippetsIn(commandLine):
    return [match.group(2) for match in _SNIPPET_RE.finditer(commandLine)]


def _runChildSnippet(commandLine, childEnv):
    """Play the part of the shell running the appended python snippet.

    Returns the text the snippet printed, given that the shell's
    environment is childEnv at that point.
    """
    snippets = _snippetsIn(commandLine)
    if not snippets:
        raise AssertionError(
            "No 'python -c' snippet found in command line: %r" % commandLine)
    code = compile(snippets[0], '<child-snippet>', 'exec')
    captured = io.StringIO()
    with mock.patch.dict(os.environ, childEnv, clear=True):
        with mock.patch('sys.stdout', captured):
            exec(code, {'__name__': '__main__'})
    return captured.getvalue()


def _wantsText(kwargs):
    return bool(
        kwargs.get('text')
        or kwargs.get('universal_newlines')
        or kwargs.get('encoding')
        or kwargs.get('errors'))


class _FakeProcess(object):
    """subprocess.Popen double that obeys Popen's type contract."""

    def __init__(self, args, kwargs, produce, returncode):
        self.args = args
        self.kwargs = kwargs
        self._produce = produce
        self._finalReturncode = returncode
        # Like the real thing, there is no exit status until the process
        # has been waited for
        self.returncode = None

    def communicate(self, input=None, timeout=None):
        out, err, tail = self._produce(self.args)
        stderrArg = self.kwargs.get('stderr')
        if stderrArg == subprocess.STDOUT:
            # The kernel interleaves them; err is "script's own stderr"
            out, err = out + err + tail, None
        else:
            out = out + tail
            if stderrArg != subprocess.PIPE:
                err = None  # not captured, so communicate() reports None
        if self.kwargs.get('stdout') != subprocess.PIPE:
            out = None
        if _wantsText(self.kwargs):
            encoding = self.kwargs.get('encoding') or 'utf-8'
            errors = self.kwargs.get('errors') or 'strict'
            out = self._decode(out, encoding, errors)
            err = self._decode(err, encoding, errors)
        self.returncode = self._finalReturncode
        return out, err

    def _decode(self, data, encoding, errors):
        if data is None:
            return None
        text = data.decode(encoding, errors)
        if self.kwargs.get('text') or self.kwargs.get('universal_newlines'):
            text = text.replace('\r\n', '\n').replace('\r', '\n')
        return text


class _PopenFactory(object):
    """Stands in for the subprocess.Popen class; records how it was called."""

    def __init__(self, produce, returncode=0):
        self._produce = produce
        self._returncode = returncode
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        return _FakeProcess(args, kwargs, self._produce, self._returncode)

    @property
    def command(self):
        return self.calls[0][0]

    @property
    def kwargs(self):
        return self.calls[0][1]


def _rawOutput(stdout=b'', stderr=b''):
    """The script's streams are exactly these bytes (nothing is appended)."""
    return lambda args: (stdout, stderr, b'')


def _shellOutput(userStdout='', childEnv=None, userStderr=''):
    """Simulate the shell for a script that succeeds.

    The user's script prints userStdout/userStderr.  Then, because the
    appended part of the command line is joined with &&, the separator is
    echoed and the appended python snippet runs against childEnv.
    """
    def produce(args):
        tail = SEP + '\n' + _runChildSnippet(args[-1], childEnv or {})
        return (userStdout.encode('utf-8'),
                userStderr.encode('utf-8'),
                tail.encode('utf-8'))
    return produce


def _cannedSuccess(args):
    """Output that is well formed for a successful run; content irrelevant"""
    return (b'', b'', (SEP + '\n{}\n').encode('utf-8'))


class _ShellPassEnvTestCase(unittest.TestCase):

    def setUp(self):
        self.out = io.StringIO()
        self.err = io.StringIO()
        self.factory = None

    def _invoke(self, produce, returncode=0, command=None, env=None,
                sameStream=False, **callArgs):
        self.factory = _PopenFactory(produce, returncode)
        errSink = self.out if sameStream else self.err
        if command is None:
            command = ['/bin/bash', '-xc', 'export FOO=bar']
        if env is None:
            env = {'PATH': '/usr/bin:/bin', 'HOME': '/home/someone'}
        with mock.patch('subprocess.Popen', self.factory):
            return ShellPassEnv().call(
                command, self.out, errSink, env, **callArgs)

    def _popenCall(self, sameStream=True, **callArgs):
        """Run call() only to see what it hands to Popen.

        Whether the (canned) output then parses is covered by other tests.
        """
        try:
            self._invoke(_cannedSuccess, sameStream=sameStream, **callArgs)
        except Exception:
            if not self.factory.calls:
                raise  # never got as far as Popen: that is a real failure
        return self.factory


class testShellPassEnv_commandLine(_ShellPassEnvTestCase):
    """What gets handed to the shell and to Popen"""

    def test_call_keepsLeadingCommandElementsAndExtendsTheLast(self):
        command = ['sudo', '-E', 'chroot', '/mnt/img', '/bin/bash', '-xc',
                   'source /tmp/in_target.d/10-thing']
        sent = self._popenCall(command=command).command
        self.assertEqual(
            ['sudo', '-E', 'chroot', '/mnt/img', '/bin/bash', '-xc'],
            sent[:-1])
        self.assertTrue(
            sent[-1].startswith('source /tmp/in_target.d/10-thing && '),
            sent[-1])

    def test_call_turnsTracingOffBeforeEmittingSeparator(self):
        line = self._popenCall().command[-1]
        self.assertIn('set +x', line)
        self.assertIn(SEP, line)
        self.assertLess(line.index('set +x'), line.index(SEP))

    def test_call_runsTheInterpreterAfterTheSeparator(self):
        line = self._popenCall().command[-1]
        self.assertIn('python3', line)
        self.assertLess(line.index(SEP), line.index('python3'))

    def test_call_snippetCompilesAsPython3(self):
        snippets = _snippetsIn(self._popenCall().command[-1])
        self.assertTrue(len(snippets) >= 1)
        for snippet in snippets:
            compile(snippet, '<snippet>', 'exec')

    def test_call_triesPython3BeforeBarePython(self):
        # Many hosts (this project's author's included) have no 'python'
        line = self._popenCall().command[-1]
        self.assertIn('python3 -c', line)
        barePython = re.search(r'(?<![\w/])python -c', line)
        if barePython is not None:
            # only acceptable as a fallback behind python3
            self.assertLess(line.index('python3 -c'), barePython.start())

    def test_call_environmentDumpIsGroupedBehindTheUserCommand(self):
        # 'a && b && x || y' also runs y when a fails, which would dump
        # (and report) an environment for a failed script.  Keeping the
        # fallback inside a { ...; } group keeps the whole chain
        # 'user command && ... && { try python3 || try python; }'
        line = self._popenCall().command[-1]
        self.assertRegex(line, r'&& \{ python3 .*\|\| python .*; \}$')

    def test_call_everyInterpreterGetsTheSameSnippet(self):
        snippets = _snippetsIn(self._popenCall().command[-1])
        self.assertEqual(1, len(set(snippets)))

    def test_call_snippetIsSafeInsideShellSingleQuotes(self):
        # The snippet is spliced into the user's command in quotes; if it
        # contained the quote character or shell expansion characters it
        # would not reach the interpreter intact.
        for snippet in _snippetsIn(self._popenCall().command[-1]):
            for ch in ("'", '"', '$', '`', '\\', '\n', '!'):
                self.assertNotIn(ch, snippet)

    def test_call_doesNotDependOnTheHostInterpreterPath(self):
        # The command may run in a chroot/docker/sudo where csmake's own
        # interpreter path does not exist.
        import sys
        self.assertNotIn(sys.executable, self._popenCall().command[-1])

    def test_call_forwardsEnvAndShellFlagToPopen(self):
        env = {'PATH': '/usr/bin'}
        kwargs = self._popenCall(env=env, shell=False).kwargs
        self.assertIs(env, kwargs['env'])
        self.assertIs(False, kwargs['shell'])

    def test_call_shellDefaultsToTrue(self):
        self.assertIs(True, self._popenCall().kwargs['shell'])

    def test_call_capturesStdoutThroughAPipe(self):
        self.assertEqual(
            subprocess.PIPE, self._popenCall().kwargs['stdout'])

    def test_call_sameStreamForBothMergesStderrIntoStdout(self):
        self.assertEqual(
            subprocess.STDOUT,
            self._popenCall(sameStream=True).kwargs['stderr'])

    def test_call_differentStreamsCapturesStderrThroughItsOwnPipe(self):
        self.assertEqual(
            subprocess.PIPE,
            self._popenCall(sameStream=False).kwargs['stderr'])


class testShellPassEnv_childSnippet(_ShellPassEnvTestCase):
    """The python snippet that runs in the shell after the user's command"""

    def _snippetOutput(self, childEnv):
        return _runChildSnippet(self._popenCall().command[-1], childEnv)

    def test_childSnippet_printsExactlyOneLine(self):
        text = self._snippetOutput({'FOO': 'bar', 'MULTI': 'a\nb'})
        self.assertTrue(text.endswith('\n'))
        self.assertEqual(1, text.count('\n'))

    def test_childSnippet_outputIsPlainAscii(self):
        # Must not depend on the locale/encoding of the shell it runs in
        text = self._snippetOutput({'GREETING': u'h\u00e9llo \u2713 \u65e5\u672c'})
        text.encode('ascii')

    def test_childSnippet_outputDecodesToTheEnvironment(self):
        childEnv = {'FOO': 'bar', 'PATH': '/usr/bin', 'EMPTY': ''}
        text = self._snippetOutput(childEnv)
        self.assertEqual(childEnv, json.loads(text))

    def test_childSnippet_nonAsciiNamesAndValues(self):
        childEnv = {u'CAF\u00c9': u'cr\u00e8me br\u00fbl\u00e9e',
                    'JP': u'\u65e5\u672c\u8a9e'}
        text = self._snippetOutput(childEnv)
        self.assertEqual(childEnv, json.loads(text))

    def test_childSnippet_valuesWithNewlinesStayOnOneLine(self):
        childEnv = {'MULTI': 'one\ntwo\r\nthree',
                    'BASH_FUNC_f%%': '() {  echo hi\n}'}
        text = self._snippetOutput(childEnv)
        self.assertEqual(1, text.count('\n'))
        self.assertEqual(childEnv, json.loads(text))


class testShellPassEnv_success(_ShellPassEnvTestCase):
    """Command exits 0: output is passed through, environment is returned"""

    def test_call_returnsZeroAndTheEnvironmentTheScriptLeftBehind(self):
        base = {'PATH': '/usr/bin:/bin', 'HOME': '/home/someone'}
        after = dict(base, FOO='bar')
        result = self._invoke(
            _shellOutput('', after), env=base)
        self.assertEqual((0, after), result)

    def test_call_environmentChangesAreVisibleToTheCaller(self):
        base = {'PATH': '/usr/bin', 'KEEP': 'me', 'DROP': 'me'}
        after = {'PATH': '/opt/bin:/usr/bin', 'KEEP': 'me', 'NEW': 'one'}
        rc, newenv = self._invoke(_shellOutput('', after), env=base)
        self.assertEqual(0, rc)
        self.assertEqual('/opt/bin:/usr/bin', newenv['PATH'])
        self.assertEqual('one', newenv['NEW'])
        self.assertNotIn('DROP', newenv)

    def test_call_returnedEnvironmentIsADictOfText(self):
        rc, newenv = self._invoke(
            _shellOutput('', {'FOO': 'bar', 'A': u'\u00e9'}))
        self.assertIsInstance(newenv, dict)
        for key, value in newenv.items():
            self.assertIsInstance(key, str)
            self.assertIsInstance(value, str)

    def test_call_stdoutGetsOnlyWhatTheScriptPrinted(self):
        self._invoke(_shellOutput('hello from the script\n', {'FOO': 'bar'}))
        self.assertEqual('hello from the script\n', self.out.getvalue())

    def test_call_outputWithNoTrailingNewlineIsKeptVerbatim(self):
        self._invoke(_shellOutput('no newline', {'FOO': 'bar'}))
        self.assertEqual('no newline', self.out.getvalue())

    def test_call_silentScriptWritesNothingToStdout(self):
        self._invoke(_shellOutput('', {'FOO': 'bar'}))
        self.assertEqual('', self.out.getvalue())

    def test_call_outputWrittenToTextSinksNeverBytes(self):
        # io.StringIO raises TypeError on bytes; make sure we got text there
        self._invoke(_shellOutput('out\n', {'A': 'b'}, userStderr='err\n'))
        self.assertEqual('out\n', self.out.getvalue())
        self.assertEqual('err\n', self.err.getvalue())

    def test_call_nonAsciiScriptOutputIsPassedThrough(self):
        self._invoke(_shellOutput(u'caf\u00e9 \u2713\n', {'A': 'b'}))
        self.assertEqual(u'caf\u00e9 \u2713\n', self.out.getvalue())

    def test_call_scriptOutputThatIsNotUtf8DoesNotBlowUp(self):
        raw = b'before \xff\xfe after\n'
        tail = (SEP + '\n' + json.dumps({'A': 'b'}) + '\n').encode('utf-8')

        def produce(args):
            return (raw, b'', tail)
        rc, newenv = self._invoke(produce)
        self.assertEqual((0, {'A': 'b'}), (rc, newenv))
        self.assertTrue(self.out.getvalue().startswith('before '))
        self.assertTrue(self.out.getvalue().endswith(' after\n'))

    def test_call_carriageReturnsInScriptOutputAreKept(self):
        # progress bars etc.; the log should see what the script printed
        self._invoke(_shellOutput('10%\r20%\r30%\n', {'A': 'b'}))
        self.assertEqual('10%\r20%\r30%\n', self.out.getvalue())


class testShellPassEnv_stderr(_ShellPassEnvTestCase):

    def test_call_differentStreamsSendsStderrToStderrOnly(self):
        self._invoke(_shellOutput(
            'to stdout\n', {'A': 'b'}, userStderr='to stderr\n'))
        self.assertEqual('to stdout\n', self.out.getvalue())
        self.assertEqual('to stderr\n', self.err.getvalue())

    def test_call_differentStreamsReturnsEnvironment(self):
        rc, newenv = self._invoke(_shellOutput(
            'x\n', {'A': 'b'}, userStderr='y\n'))
        self.assertEqual((0, {'A': 'b'}), (rc, newenv))

    def test_call_sameStreamWritesMergedOutputOnce(self):
        rc, newenv = self._invoke(
            _shellOutput('to stdout\n', {'A': 'b'}, userStderr='to stderr\n'),
            sameStream=True)
        self.assertEqual((0, {'A': 'b'}), (rc, newenv))
        self.assertEqual('to stdout\nto stderr\n', self.out.getvalue())

    def test_call_sameStreamNeverTreatsMissingStderrAsAnError(self):
        # With stderr merged into stdout Popen reports None for stderr
        rc, newenv = self._invoke(
            _shellOutput('', {'A': 'b'}), sameStream=True)
        self.assertEqual(0, rc)


class testShellPassEnv_environmentTransport(_ShellPassEnvTestCase):
    """The environment survives the trip from child to parent unchanged"""

    def _roundTrip(self, childEnv, userStdout=''):
        rc, newenv = self._invoke(_shellOutput(userStdout, childEnv))
        self.assertEqual(0, rc)
        return newenv

    def test_call_nonAsciiNamesAndValuesRoundTrip(self):
        childEnv = {u'CAF\u00c9': u'cr\u00e8me br\u00fbl\u00e9e',
                    'JP': u'\u65e5\u672c\u8a9e', 'SYMBOL': u'\u2713 \U0001F600'}
        self.assertEqual(childEnv, self._roundTrip(childEnv))

    def test_call_valuesWithNewlinesRoundTrip(self):
        childEnv = {'MULTI': 'one\ntwo\r\nthree\n',
                    'LEADING': '\n\nstarts with blank lines',
                    'BASH_FUNC_deploy%%': '() {  echo deploying\n}'}
        self.assertEqual(childEnv, self._roundTrip(childEnv))

    def test_call_valuesLookingLikeTheSeparatorRoundTrip(self):
        childEnv = {'TRICKY': SEP,
                    'TRICKIER': 'a\n' + SEP + '\nb',
                    'ENDS_WITH_SEP': 'x' + SEP,
                    'BEFORE': 'y',
                    }
        self.assertEqual(childEnv, self._roundTrip(childEnv))

    def test_call_valuesWithQuotesBackslashesAndEscapesRoundTrip(self):
        childEnv = {'Q': '"double" \'single\' `tick` $VAR $(cmd)',
                    'BS': 'C:\\path\\to\\thing\\',
                    'LOOKS_ESCAPED': '\\u00e9 \\n \\x41 \\\\',
                    'JSONISH': '{"a": [1, 2, {"b": null}]}'}
        self.assertEqual(childEnv, self._roundTrip(childEnv))

    def test_call_emptyValuesAndEmptyEnvironmentRoundTrip(self):
        self.assertEqual({'EMPTY': ''}, self._roundTrip({'EMPTY': ''}))
        self.assertEqual({}, self._roundTrip({}))

    def test_call_valuesThatAreNotValidUtf8RoundTrip(self):
        # os.environ decodes undecodable bytes to lone surrogates
        # (surrogateescape); passing the value back to Popen(env=) restores
        # the original bytes, so the round trip must keep them intact.
        childEnv = {'RAW': 'a\udcffb', 'LATIN1': 'caf\udce9'}
        self.assertEqual(childEnv, self._roundTrip(childEnv))

    def test_call_largeEnvironmentRoundTrips(self):
        childEnv = dict(('VAR_%d' % i, 'value-%d-' % i * 20) for i in range(500))
        self.assertEqual(childEnv, self._roundTrip(childEnv))

    def test_call_scriptOutputEndingWithSeparatorTextIsNotConfused(self):
        # The script itself printed the separator, with and without a
        # trailing newline.  The script's output must be preserved in full
        # and the real environment still recovered.
        for printed in (SEP + '\n', SEP, 'abc' + SEP + '\n',
                        'one\n' + SEP + '\ntwo\n' + SEP + '\n'):
            self.setUp()
            childEnv = {'FOO': 'bar'}
            rc, newenv = self._invoke(_shellOutput(printed, childEnv))
            self.assertEqual((0, childEnv), (rc, newenv), printed)
            self.assertEqual(printed, self.out.getvalue(), printed)

    def test_call_scriptOutputThatLooksLikeAnEnvironmentIsNotUsed(self):
        printed = SEP + '\n{"EVIL": "yes"}\n'
        rc, newenv = self._invoke(_shellOutput(printed, {'FOO': 'bar'}))
        self.assertEqual({'FOO': 'bar'}, newenv)
        self.assertEqual(printed, self.out.getvalue())

    def test_call_nothingExecutableIsDeserializedFromScriptOutput(self):
        # The environment comes from a process that just ran arbitrary user
        # scripts (possibly inside an image being built).  It must never be
        # interpreted with a deserializer that can execute code.
        import pickle
        calls = []

        def boom(*args, **kwargs):
            calls.append(args)
            raise AssertionError("pickle must not be used")
        with mock.patch.object(pickle, 'loads', boom):
            with mock.patch.object(pickle, 'load', boom):
                self._roundTrip({'FOO': 'bar'})
        self.assertEqual([], calls)


class testShellPassEnv_failure(_ShellPassEnvTestCase):
    """Command exits non-zero: (rc, None) and the output still gets out"""

    def test_call_nonZeroExitReturnsCodeAndNoEnvironment(self):
        result = self._invoke(
            _rawOutput(b'it broke\n', b'details\n'), returncode=3)
        self.assertEqual((3, None), result)

    def test_call_nonZeroExitWritesOutputThrough(self):
        self._invoke(_rawOutput(b'it broke\n', b'details\n'), returncode=3)
        self.assertEqual('it broke\n', self.out.getvalue())
        self.assertEqual('details\n', self.err.getvalue())

    def test_call_nonZeroExitWithMergedStreamsWritesOutputOnce(self):
        result = self._invoke(
            _rawOutput(b'it broke\n', b'details\n'), returncode=3,
            sameStream=True)
        self.assertEqual((3, None), result)
        self.assertEqual('it broke\ndetails\n', self.out.getvalue())

    def test_call_nonZeroExitIsReportedForEveryCode(self):
        for code in (1, 2, 126, 127, 130, 255):
            self.setUp()
            self.assertEqual(
                (code, None),
                self._invoke(_rawOutput(b'x\n'), returncode=code))

    def test_call_nonZeroExitIgnoresASeparatorInTheOutput(self):
        output = ('before\n' + SEP + '\n{"EVIL": "yes"}\n').encode('utf-8')
        result = self._invoke(_rawOutput(output), returncode=1)
        self.assertEqual((1, None), result)
        self.assertEqual(output.decode('utf-8'), self.out.getvalue())

    def test_call_nonZeroExitWithNonUtf8OutputDoesNotBlowUp(self):
        result = self._invoke(
            _rawOutput(b'bad \xff byte\n', b'worse \xc3\x28\n'), returncode=2)
        self.assertEqual((2, None), result)
        self.assertIn('bad ', self.out.getvalue())
        self.assertIn('worse ', self.err.getvalue())

    def test_call_nonZeroExitWithNoOutputWritesNothing(self):
        result = self._invoke(_rawOutput(), returncode=9)
        self.assertEqual((9, None), result)
        self.assertEqual('', self.out.getvalue())
        self.assertEqual('', self.err.getvalue())

    def test_call_environmentCaptureInterpreterMissingIsAFailure(self):
        # The user's script worked but neither python3 nor python exists in
        # the context the command ran in: the && chain makes the exit
        # status 127 and the shell complains on stderr.
        result = self._invoke(
            _rawOutput(b'script ran\n' + (SEP + '\n').encode('utf-8'),
                       b'bash: python: command not found\n'),
            returncode=127)
        self.assertEqual((127, None), result)
        self.assertIn('script ran', self.out.getvalue())
        self.assertIn('command not found', self.err.getvalue())


class testShellPassEnv_badPayload(_ShellPassEnvTestCase):
    """Exit status 0 but the environment cannot be recovered.

    (e.g. the script ended the shell itself with 'exit 0', so the appended
    part never ran, or the interpreter produced garbage.)  Callers use the
    environment when the status is 0, so this must not be handed back as a
    success.  The output is still written out before the error is raised.
    """

    def test_call_noSeparatorRaisesAndKeepsOutput(self):
        with self.assertRaises(ValueError):
            self._invoke(_rawOutput(b'script said exit 0\n'))
        self.assertEqual('script said exit 0\n', self.out.getvalue())

    def test_call_noOutputAtAllRaises(self):
        with self.assertRaises(ValueError):
            self._invoke(_rawOutput(b''))

    def test_call_separatorWithEmptyPayloadRaisesAndKeepsOutput(self):
        output = ('some output\n' + SEP + '\n').encode('utf-8')
        with self.assertRaises(ValueError):
            self._invoke(_rawOutput(output))
        self.assertEqual('some output\n', self.out.getvalue())

    def test_call_separatorWithBlankPayloadRaises(self):
        output = ('out\n' + SEP + '\n   \n\n').encode('utf-8')
        with self.assertRaises(ValueError):
            self._invoke(_rawOutput(output))

    def test_call_malformedJsonPayloadRaises(self):
        output = ('out\n' + SEP + '\n{"A": "b"\n').encode('utf-8')
        with self.assertRaises(ValueError):
            self._invoke(_rawOutput(output))
        self.assertEqual('out\n', self.out.getvalue())

    def test_call_truncatedPayloadRaises(self):
        full = json.dumps({'A': 'b' * 100})
        output = ('out\n' + SEP + '\n' + full[:50]).encode('utf-8')
        with self.assertRaises(ValueError):
            self._invoke(_rawOutput(output))

    def test_call_payloadThatIsNotAnObjectRaises(self):
        for payload in ('["A=b"]', '"A=b"', '42', 'null', 'true'):
            self.setUp()
            output = ('out\n' + SEP + '\n' + payload + '\n').encode('utf-8')
            with self.assertRaises(ValueError, msg=payload):
                self._invoke(_rawOutput(output))

    def test_call_payloadWithNonTextValuesRaises(self):
        for payload in ('{"A": 1}', '{"A": null}', '{"A": ["b"]}',
                        '{"A": {"b": "c"}}', '{"A": true}'):
            self.setUp()
            output = ('out\n' + SEP + '\n' + payload + '\n').encode('utf-8')
            with self.assertRaises(ValueError, msg=payload):
                self._invoke(_rawOutput(output))

    def test_call_pickleLookingPayloadRaises(self):
        # What the Python 2 implementation used to put on the wire
        output = ('out\n' + SEP + "\n(dp0\nS'A'\np1\nS'b'\np2\ns.\n"
                  ).encode('utf-8')
        with self.assertRaises(ValueError):
            self._invoke(_rawOutput(output))

    def test_call_badPayloadWithSeparateStreamsStillWritesStderr(self):
        output = ('out\n' + SEP + '\n').encode('utf-8')
        with self.assertRaises(ValueError):
            self._invoke(_rawOutput(output, b'warning\n'))
        self.assertEqual('warning\n', self.err.getvalue())


class testShellPassEnv_popenContract(_ShellPassEnvTestCase):
    """Guard the double itself: it must behave like the real Popen"""

    def _communicate(self, produce, **kwargs):
        factory = _PopenFactory(produce, 0)
        proc = factory(['x'], **kwargs)
        return proc.communicate()

    def test_double_returnsBytesByDefault(self):
        out, err = self._communicate(
            _rawOutput(b'o', b'e'),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual((b'o', b'e'), (out, err))

    def test_double_returnsTextOnlyInTextMode(self):
        for flag in ({'text': True}, {'universal_newlines': True},
                     {'encoding': 'utf-8'}):
            out, err = self._communicate(
                _rawOutput(b'o', b'e'),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, **flag)
            self.assertEqual(('o', 'e'), (out, err))

    def test_double_textModeIsStrictAboutBadBytes(self):
        with self.assertRaises(UnicodeDecodeError):
            self._communicate(
                _rawOutput(b'\xff'),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_double_reportsNoneForStreamsThatWereNotPiped(self):
        out, err = self._communicate(
            _rawOutput(b'o', b'e'),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual((b'oe', None), (out, err))

    def test_double_hasNoReturncodeUntilCommunicate(self):
        proc = _PopenFactory(_rawOutput(), 5)(['x'], stdout=subprocess.PIPE)
        self.assertIsNone(proc.returncode)
        proc.communicate()
        self.assertEqual(5, proc.returncode)
