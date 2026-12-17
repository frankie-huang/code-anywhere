"""start-server.sh 的进程归属判定：is_running → _pid_owned_by_project。

钉住 busybox 兼容修复：原 `ps -p "$pid" -o command=` 在 busybox 下恒为空，
服务永远被判未运行且状态文件被清。修后 Linux 读 /proc，无 /proc（macOS）
或 cmdline 不可读（hidepid）时回退 ps；线程 TID / 僵尸 / 已退出 / 无关进程 /
目录拷贝 / 非数字 pid 均判未运行并清状态。

start-server.sh 顶层有 mkdir 与子命令分发，不能整体 source——按函数名提取
两个函数后注入 get_pid / _state_clear stub 执行。归属判定只看进程命令行与
PROJECT_ROOT 的子串匹配（外加 Tgid 核对），不要求 argv 里的 main.py 文件
存在，故 PROJECT_ROOT 直接取仓库根、被测进程用真实子进程并把伪造的
main.py 路径放进 argv。降权（kill -0 返回 EPERM）识别需要跨用户进程，靠
setpriv 实机验证，不在本测试范围。
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, 'src', 'setup', 'start-server.sh')
FAKE_MAIN = os.path.join(ROOT, 'src', 'server', 'main.py')
LINUX_PROC = os.path.isdir('/proc/self')

# Linux 下放到 PATH 最前的 ps 垫片：模拟 busybox（恒失败）并留痕。用可执行
# 文件而非 shell 函数，连 `command ps` 也拦得住；留痕走 fd 9——被测代码对
# ps 的 2>/dev/null 会吞掉 stderr 里的痕迹。macOS 的回退分支要用真 ps，不注入
PS_SHIM = '#!/bin/sh\nprintf \'PS_CALLED\\n\' >&9\nexit 1\n'


def _extract_function(script, name):
    """按函数名提取定义，到独占一行的顶格 } 结束（函数体内的 } 都带缩进）"""
    with open(script, encoding='utf-8') as f:
        text = f.read()
    match = re.search('^' + re.escape(name) + r'\(\) \{\n.*?^\}[ \t]*$',
                      text, re.S | re.M)
    assert match, 'function not found: ' + name
    return match.group(0)


FUNCTIONS = (_extract_function(SCRIPT, '_pid_owned_by_project') + '\n' +
             _extract_function(SCRIPT, 'is_running') + '\n')


class TestIsRunning(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.ps_dir = None
        if not LINUX_PROC:
            return
        cls.ps_dir = tempfile.mkdtemp(prefix='start-server-ps-shim-')
        try:
            shim = os.path.join(cls.ps_dir, 'ps')
            with open(shim, 'w', encoding='utf-8') as f:
                f.write(PS_SHIM)
            os.chmod(shim, 0o755)
            # 自检：垫片须经同一 PATH 可执行并留痕——临时目录挂 noexec 时 bash 会
            # 跳过它去找真 ps，「不咨询 ps」的断言就成了空话
            env = dict(os.environ, PATH=cls.ps_dir + os.pathsep + os.environ.get('PATH', ''))
            check = subprocess.run(['/bin/bash', '-c', 'exec 9>&2; command ps'],
                                   env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            if b'PS_CALLED' not in check.stderr:
                raise RuntimeError('ps shim not effective under ' + cls.ps_dir)
        except BaseException:
            # setUpClass 抛异常时 unittest 不会调用 tearDownClass，就地清理
            shutil.rmtree(cls.ps_dir, ignore_errors=True)
            raise

    @classmethod
    def tearDownClass(cls):
        if cls.ps_dir:
            shutil.rmtree(cls.ps_dir, ignore_errors=True)

    def _spawn(self, argv):
        proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def _spawn_with_path(self, main_py):
        """命令行含指定 main.py 路径的常驻进程。经 /bin/bash 而非解释器启动：
        argv 里不能再出现别的含 PROJECT_ROOT 的路径（如仓库内 .venv 的解释器），
        否则目录拷贝用例会被解释器路径判成本服务。让 bash 用内建 read 等待
        测试持有的 stdin：进程只有 bash 一个（不再拉起 sleep），清理时关掉
        管道、read 读到 EOF 它就自行退出，只需 wait 回收
        """
        proc = subprocess.Popen(['/bin/bash', '-c', 'read x', 'ignored', main_py],
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.stdin.close)
        return proc

    def _spawn_python(self, code):
        """带 main.py 路径的 python 子进程（作为 -c 的多余 argv），用于需要线程 / 立即退出的用例"""
        return self._spawn([sys.executable, '-c', code, FAKE_MAIN])

    def _is_running(self, state_pid):
        """回放状态文件里的 pid 跑 is_running，返回 (是否运行中, 是否清状态, 是否调用 ps)"""
        code = 'exec 9>&2\n' + FUNCTIONS + (
            'get_pid() { printf \'%s\' "$STATE_PID"; }\n'
            '_state_clear() { printf \'CLEARED\\n\'; }\n'
            'is_running; printf \'RC=%s\\n\' "$?"\n')
        path = os.environ.get('PATH', '')
        if LINUX_PROC:
            path = self.ps_dir + os.pathsep + path
        env = dict(os.environ, PROJECT_ROOT=ROOT, STATE_PID=str(state_pid), PATH=path)
        # 脚本经 stdin 以 UTF-8 传入：C locale 下 argv 按 ASCII 编码，中文注释过不去
        result = subprocess.run(
            ['/bin/bash', '-s'], input=code.encode('utf-8'), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stdout = result.stdout.decode('utf-8', 'replace')
        stderr = result.stderr.decode('utf-8', 'replace')
        # is_running 自身不得有输出：stdout 只允许 stub 的 CLEARED 行和末尾的 RC 行
        # （state 子命令的输出被 setup_common.py 当 JSON 读），stderr 除 ps 垫片留痕外为空
        self.assertRegex(stdout, r'^(CLEARED\n)?RC=\d+\n\Z')
        self.assertEqual(stderr.replace('PS_CALLED\n', ''), '')
        return stdout.startswith('RC=0'), 'CLEARED' in stdout, 'PS_CALLED' in stderr

    def _assert_not_running(self, state_pid):
        """判未运行并清状态；Linux 上全程不咨询 ps"""
        running, cleared, ps_called = self._is_running(state_pid)
        self.assertFalse(running)
        self.assertTrue(cleared)
        if LINUX_PROC:
            self.assertFalse(ps_called)

    def _wait_for(self, probe):
        """每 0.1s 探测一次、最多 3s；probe 返回 None 表示尚未就绪，False 表示已无望"""
        for _ in range(30):
            value = probe()
            if value is False:
                return None
            if value is not None:
                return value
            time.sleep(0.1)
        return None

    def _process_state(self, pid):
        """进程状态码首字母（R/S/Z…），进程不存在返回 None"""
        if LINUX_PROC:
            try:
                with open(f'/proc/{pid}/stat', 'rb') as f:
                    stat = f.read()
            except OSError:
                return None
            # comm 按字节截断、可能切断多字节字符，不能整体按文本解码；comm 还可能
            # 含空格与括号，按字节取最后一个 ) 之后的状态字段
            return stat.rsplit(b')', 1)[1].split()[0].decode('ascii', 'replace')
        result = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                universal_newlines=True)
        return result.stdout.strip()[:1] or None

    def test_owned_process_is_running(self):
        proc = self._spawn_with_path(FAKE_MAIN)
        running, cleared, ps_called = self._is_running(proc.pid)
        self.assertTrue(running)
        self.assertFalse(cleared)
        if LINUX_PROC:
            self.assertFalse(ps_called)

    def test_sibling_deployment_copy_is_not_owned(self):
        # 目录拷贝是另一套部署，命令行只差一个后缀：归属匹配靠 PROJECT_ROOT
        # 末尾的 / 划界，少了它就会把拷贝认成本服务（stop 误停）
        proc = self._spawn_with_path(FAKE_MAIN.replace(ROOT, ROOT + '-copy', 1))
        self._assert_not_running(proc.pid)

    def test_foreign_process_clears_state(self):
        proc = self._spawn(['sleep', '300'])
        self._assert_not_running(proc.pid)

    def test_exited_pid_clears_state(self):
        proc = self._spawn([sys.executable, '-c', 'pass'])
        proc.wait()
        self._assert_not_running(proc.pid)

    def test_non_numeric_pid_clears_state(self):
        # self/fd 与 -l 不同：/proc/self/fd 是存在的目录，没有数字守卫会落到 ps 分支
        for state_pid in ('-l', 'self/fd'):
            with self.subTest(state_pid=state_pid):
                self._assert_not_running(state_pid)

    def test_zombie_owned_process_is_not_running(self):
        # 子进程立即退出而父进程（本测试）不 wait：仍在进程表里但已死——
        # Linux 的 cmdline 为空、macOS 的 ps 只给 zombie 标记，都不算运行中；
        # 清理阶段由 _spawn 登记的 wait() 回收
        proc = self._spawn_python('pass')

        def zombie():
            state = self._process_state(proc.pid)
            if state is None:
                return False
            return True if state == 'Z' else None

        if self._wait_for(zombie) is None:
            self.fail('exited child not observable as zombie')

        self._assert_not_running(proc.pid)

    @unittest.skipUnless(LINUX_PROC, 'threads only visible via /proc')
    def test_thread_tid_is_not_the_service(self):
        code = ('import threading, time\n'
                'threading.Thread(target=time.sleep, args=(300,), daemon=True).start()\n'
                'time.sleep(300)\n')
        proc = self._spawn_python(code)

        def secondary_thread():
            try:
                others = [t for t in os.listdir(f'/proc/{proc.pid}/task') if t != str(proc.pid)]
            except OSError:
                return False
            return int(others[0]) if others else None

        tid = self._wait_for(secondary_thread)
        if tid is None:
            self.fail('secondary thread not observed')
        # 主进程 pid 判运行中、不清状态、不咨询 ps；线程 TID 判未运行并清状态
        self.assertEqual(self._is_running(proc.pid), (True, False, False))
        self._assert_not_running(tid)


class TestStartServicePortFallback(unittest.TestCase):
    """已在运行的进程做就绪检测时端口从哪来：state 记录优先，缺失时回退配置

    state 缺失只见于旧版 PID 文件迁移场景（server.state 还没写、只有 server.pid）。
    show_status / stop_service 都有 get_config 回退，这里补同款。
    """

    def _ready_port(self, state_port, configured_port):
        """跑 start_service 的 is_running 分支，返回 _http_ready 收到的端口

        get_pid 恒返回 1（不关心具体 pid），is_running 恒真；只走到就绪判定就 return
        """
        code = ('\n'.join(_extract_function(SCRIPT, name) for name in ('start_service',)) + '\n'
                'is_running() { return 0; }\n'
                'get_pid() { printf 1; }\n'
                '_state_read() { printf \'%s\' "$STATE_PORT"; }\n'
                'get_config() { printf \'%s\' "$CONFIGURED_PORT"; }\n'
                '_http_ready() { printf \'PORT=%s\\n\' "$2"; return 0; }\n'
                'start_service\n')
        env = dict(os.environ, STATE_PORT=state_port, CONFIGURED_PORT=configured_port,
                   LOG_DIR='/nonexistent', RUNTIME_DIR='/nonexistent', PROJECT_ROOT=ROOT)
        result = subprocess.run(['/bin/bash', '-s'], input=code.encode('utf-8'), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(0, result.returncode, result.stderr.decode('utf-8', 'replace'))
        return result.stdout.decode('utf-8', 'replace')

    def test_state_port_wins_when_present(self):
        out = self._ready_port(state_port='18001', configured_port='18002')
        self.assertIn('already running', out)
        self.assertIn('PORT=18001', out)

    def test_falls_back_to_configured_port(self):
        """state 没有 port（旧版 PID 文件）：用 .env 配置的端口做就绪探测"""
        out = self._ready_port(state_port='', configured_port='18002')
        self.assertIn('already running', out)
        self.assertIn('PORT=18002', out)


if __name__ == '__main__':
    unittest.main()
