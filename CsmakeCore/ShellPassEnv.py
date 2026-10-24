# <copyright>
# (c) Copyright 2017 Hewlett Packard Enterprise Development LP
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
import json
import subprocess

class ShellPassEnv:
    """Run a shell command and hand back the environment it ended up with.

    The last element of the command (the script text given to 'sh -c') gets
    a trailer appended.  If the user's script succeeds, the trailer prints
    ENV_SEP on a line by itself and then the environment as a single line
    of JSON.  call() splits that back off the output.

    Why the environment is a single line of ASCII JSON:
      * values may hold newlines, quotes, non-ASCII text or bytes that are
        not valid in the locale; JSON escapes all of them, so the line
        survives whatever encoding the shell happens to use
      * it is data only.  The output comes from a process that just ran
        arbitrary scripts (possibly inside an image being built), so it must
        never be fed to a deserializer that can execute code (pickle).
      * json.dumps never emits a raw newline, so the last "ENV_SEP\\n" in the
        output is always the real separator, even if the script printed
        the separator text itself or an environment value contains it.

    Why 'python3' with a fall back to 'python', never sys.executable:
    the command may run somewhere csmake's interpreter path does not exist
    (chroot, docker, sudo), and many hosts have python3 but no 'python'.
    The snippet is deliberately valid Python 2 and 3 so the fall back works on
    older images.  One known artifact of using python to read the
    environment: CPython 3.7+ may add LC_CTYPE to it under a C/POSIX locale
    (PEP 538).
    """

    ENV_SEP='~~~~~~~ START ENV ~~~~~~~'

    # Must stay free of quotes, $, backslashes and newlines: it is placed
    # inside single quotes in a shell command line.
    ENV_DUMP_SNIPPET = 'import os, json; print(json.dumps(dict(os.environ)))'

    # python3's complaints are dropped because a missing/failed python3 just
    # means trying 'python'; the last resort is left noisy so that a host
    # with no interpreter at all says "command not found" in the output.
    ENV_DUMP_COMMAND = "{ python3 -c '%(snippet)s' 2>/dev/null || python -c '%(snippet)s'; }" % {
        'snippet': ENV_DUMP_SNIPPET }

    def call(self, command, stdout, stderr, env, shell=True):
        """Run command (its last element is the script text).

        Returns (0, environment_dict) when the command succeeds and
        (returncode, None) when it fails.  Whatever the command printed is
        written to stdout and stderr in both cases.  If stdout and stderr
        are the same object the command's stderr is merged into its stdout.

        Raises ValueError, after the output has been written, if the command
        succeeded but the environment could not be recovered from its
        output; for example because the script ended the shell itself with
        'exit 0', so the trailer never ran.
        """
        actualStdout = subprocess.PIPE
        if stdout == stderr:
            actualStderr = subprocess.STDOUT
        else:
            actualStderr = subprocess.PIPE

        actual = '%s && set +x && echo "%s" && %s' % (
            command[-1],
            ShellPassEnv.ENV_SEP,
            ShellPassEnv.ENV_DUMP_COMMAND )
        command[-1] = actual
        #TODO: Consider parameter: executable='/bin/bash'
        proc = subprocess.Popen(command, stdout=actualStdout, stderr=actualStderr, env=env, shell=shell)
        stdoutResult, stderrResult = proc.communicate()
        result = proc.returncode
        stdoutText = ShellPassEnv._toText(stdoutResult)
        stderrText = ShellPassEnv._toText(stderrResult)
        if result == 0:
            userOutput, payload = ShellPassEnv._splitEnvironment(stdoutText)
            stdout.write(userOutput)
            if stdout != stderr:
                stderr.write(stderrText)
            newenv = ShellPassEnv._parseEnvironment(payload)
            return(result, newenv)
        else:
            stdout.write(stdoutText)
            if stdout != stderr:
                stderr.write(stderrText)
            return(result, None)

    @staticmethod
    def _toText(output):
        # communicate() gives bytes (or None for a stream that was not
        # piped).  Scripts can print anything, so undecodable bytes are
        # replaced rather than allowed to fail the whole step after the
        # fact; the environment itself is ASCII and cannot be affected.
        if output is None:
            return ''
        if isinstance(output, bytes):
            return output.decode('utf-8', 'replace')
        return output

    @staticmethod
    def _splitEnvironment(output):
        """Returns (what the script printed, text after the separator).

        The second item is None if the separator was never printed."""
        marker = ShellPassEnv.ENV_SEP + '\n'
        at = output.rfind(marker)
        if at < 0:
            return (output, None)
        return (output[:at], output[at + len(marker):])

    @staticmethod
    def _parseEnvironment(payload):
        # Careful: error messages must not repeat the payload, it holds
        # every variable in the environment (secrets included).
        if payload is None:
            raise ValueError(
                "The command succeeded but did not reach the end of its "
                "script, so its environment could not be read")
        payload = payload.strip()
        if len(payload) == 0:
            raise ValueError(
                "The command succeeded but printed no environment")
        try:
            newenv = json.loads(payload)
        except ValueError as e:
            raise ValueError(
                "The command's environment was not valid JSON: %s" % str(e))
        if not isinstance(newenv, dict):
            raise ValueError(
                "The command's environment was %s, not a dictionary" %
                type(newenv).__name__)
        for key, value in newenv.items():
            if not isinstance(value, str):
                raise ValueError(
                    "The command's environment holds a non-text value (%s)" %
                    type(value).__name__)
        return newenv
