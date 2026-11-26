"""Run the real prompt_toolkit renderer on a Linux pseudo-terminal."""
import os
import select
import subprocess
import sys
import time
import unittest

CHILD = r'''
import asyncio, os
from prompt_toolkit import PromptSession
from prompt_toolkit.patch_stdout import patch_stdout
from awfl.consumer.live_responses import LiveResponses
from awfl.response_handler.event_logger import process_event
from awfl.utils.logging import log_lines
async def main():
    scope=("p","s")
    state=LiveResponses()
    state.select(scope)
    prompt=PromptSession()
    state.invalidate=prompt.app.invalidate
    def event(n, **d):
        return dict(responseId="r",attemptId="a",sequence=n,**d)
    async def drive():
        await asyncio.sleep(.2)
        state.feed(scope,"response.started",event(0))
        state.feed(scope,"response.delta",event(1,content="FIRST_VISIBLE"))
        await asyncio.sleep(.7)
        state.feed(scope,"response.delta",event(2,content=" SECOND_VISIBLE"))
        await asyncio.sleep(.7)
        state.feed(scope,"response.provider_finished",event(3,hasText=True))
        final={"responseId":"r","content":"AUTHORITATIVE_FINAL","cost":.001}
        state.durable(scope,final)
        process_event(final)
    with patch_stdout():
        task=asyncio.create_task(drive())
        result=await prompt.prompt_async(lambda:state.prompt(scope,"fixture"))
        await task
    print("INPUT_RESULT:"+result,flush=True)
    print("FINAL_LOG_COUNT:"+str(sum("AUTHORITATIVE_FINAL" in line for line in log_lines)),flush=True)
asyncio.run(main())
'''

@unittest.skipUnless(os.name == "posix", "requires a POSIX pseudo-terminal")
class TerminalTest(unittest.TestCase):
    def test_actual_terminal_shows_deltas_before_final_and_retains_input(self):
        import pty
        import fcntl
        import termios
        import struct

        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
        env = {**os.environ, "TERM":"xterm-256color", "PYTHONUNBUFFERED":"1"}
        env.pop("AWFL_NO_REPL", None)
        child = subprocess.Popen([sys.executable, "-c", CHILD], stdin=slave, stdout=slave, stderr=slave, env=env)
        os.close(slave)
        output = bytearray()

        def wait_for(text):
            needle=text.encode()
            until=time.monotonic()+8
            while needle not in output and time.monotonic()<until:
                if select.select([master], [], [], .2)[0]:
                    try:
                        chunk=os.read(master, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    output.extend(chunk)
            self.assertIn(needle, output, bytes(output[-4000:]).decode(errors="replace"))

        try:
            wait_for("FIRST_VISIBLE")
            self.assertNotIn(b"AUTHORITATIVE_FINAL",output)
            os.write(master,b"draft")
            wait_for("SECOND_VISIBLE")
            self.assertNotIn(b"AUTHORITATIVE_FINAL",output)
            wait_for("AUTHORITATIVE_FINAL")
            os.write(master,b"\r")
            wait_for("INPUT_RESULT:draft")
            wait_for("FINAL_LOG_COUNT:1")
            self.assertEqual(child.wait(timeout=5),0)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
            os.close(master)
