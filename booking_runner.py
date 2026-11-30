"""NEU one-shot booking runner, adapted to the observed 2026-10-19 form.

References (source review, not a claim of upstream warranty/license):
https://github.com/Jian2032/neu_badminton_tool
https://github.com/MeowgicalAI/Auto-Reservation
"""
import ctypes
import json
import logging
import os
from pathlib import Path
import secrets
import threading
from time import monotonic
from urllib.parse import urlsplit

from selenium import webdriver
from selenium.common.exceptions import WebDriverException, SessionNotCreatedException
from selenium.webdriver.common.by import By
from booking_rules import now, candidates, validate_config
from availability_reader import FORM_FILL_SCRIPT, PANEL_SCRIPT, PAGE_SNAPSHOT_SCRIPT, venue_request_url

LOGGER = logging.getLogger('neu_court_booking')
COURT_NAMES = {f'{number}号羽毛球场' for number in range(1, 13)}
FORM_INDICES = {str(index) for index in range(12)}

class Halt(Exception):
    pass


class Runner:
    def __init__(self, config, runtime, publish, approve_terms=None):
        self.config = config
        self.runtime = Path(runtime)
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.approve_terms = approve_terms
        self.publish = publish
        self.stop = threading.Event()
        self.driver = None
        self.state = 'READY'
        self.release, self.deadline = validate_config(self.config)
        self.submission = None
        self.validation_watch = None
        self.validation_sequence = None
        self.validation_retry = False
        self.occupied_slots = set()
        self.refresh_requested = threading.Event()
        self.page_marker = None
        self.page_loading = False
        self.page_request_url = None
        self.thread = threading.Thread(target=self.run, daemon=True)

    def report(self, state, message, **extra):
        self.state = state
        value = {'state': state, 'message': message, 'updated_at': now().isoformat(),
                 'release_at': self.config['release_at'], 'stop_at': self.config['stop_at'],
                 'target_date': self.config['target_date'], **extra}
        temporary = (self.runtime / 'status.json').with_suffix('.tmp')
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace((self.runtime / 'status.json'))
        self.publish(message)
        LOGGER.info('%s %s', state, message)

    def alert(self):
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass

    def check_target_page(self):
        url = self.driver.current_url
        if urlsplit(url).hostname == 'pass.neu.edu.cn':
            return None
        if not venue_request_url(url, self.config['booking_url']):
            raise Halt('当前页面不是已核验的羽毛球馆直达页，请打开目标页面后重新启动程序。')
        panels = self.driver.execute_script(PANEL_SCRIPT)
        if not panels or len(panels) < 12:
            return None
        return self.validate_panels(panels)

    def validate_panels(self, panels):
        if not isinstance(panels, list) or any(not isinstance(panel, dict) for panel in panels):
            raise Halt('场次列表格式变化，暂停等待核验。')
        if len(panels) != 12:
            raise Halt('页面未显示预期的12块羽毛球场，暂停等待核验。')
        if (any(not isinstance(panel.get('slots'), list)
                or any(not isinstance(slot, str) for slot in panel['slots']) for panel in panels)
                or {panel.get('name') for panel in panels} != COURT_NAMES
                or {panel.get('index') for panel in panels} != FORM_INDICES):
            raise Halt('场地名称、表单编号或场次格式变化，暂停等待核验。')
        # Before the task day the site can still show today's courts. Validate
        # their date here and let the caller filter slots only once per read.
        current = now()
        today = current.date().isoformat()
        expected = self.config['target_date']
        if current < self.release and today < expected:
            expected = today
        if any(panel.get('date') != expected for panel in panels):
            raise ValueError('页面日期与目标日期不一致，停止自动预约。')
        if today != expected:
            raise Halt('已不是配置中的预约日期，停止。')
        return panels

    def start_page_request(self):
        """Navigate once; the marker prevents using the previous document while queued."""
        target = venue_request_url(self.driver.current_url, self.config['booking_url'])
        if not target and self.driver.current_url.startswith('chrome-error://'):
            target = self.page_request_url
        if not target:
            raise Halt('当前页面不是目标场馆，请在浏览器打开南湖羽毛球馆后重试。')
        self.page_request_url = target
        self.page_marker = secrets.token_hex(16)
        self.driver.execute_script('window.__neuOldDocument = arguments[0];', self.page_marker)
        self.page_loading = True
        self.refresh_requested.clear()
        self.report('WAITING_PAGE', '已请求一次场馆页面，正在等待学校响应；请勿反复刷新。')
        self.driver.get(target)

    def read_availability(self):
        """Inspect the current browser document only; never poll the school server."""
        url = self.driver.current_url
        host = urlsplit(url).hostname
        if host == 'pass.neu.edu.cn':
            return 'login', None
        if self.page_loading and url.startswith('chrome-error://'):
            self.page_loading = False
            return 'rejected', None
        if not venue_request_url(url, self.config['booking_url']):
            if self.page_loading and host == 'book.neu.edu.cn':
                return 'waiting', None
            raise Halt('浏览器已离开目标场馆页，请核对页面。')
        snapshot = self.driver.execute_script(PAGE_SNAPSHOT_SCRIPT, self.page_marker)
        if not isinstance(snapshot, dict):
            raise Halt('无法读取场馆页面，请核对浏览器。')
        if self.page_loading and snapshot.get('previous'):
            return 'waiting', None
        panels = snapshot.get('panels')
        if not isinstance(panels, list):
            raise Halt('场馆页面格式变化，请核对浏览器。')
        if snapshot.get('ready') != 'complete':
            return 'waiting', None
        if len(panels) < 12:
            status = snapshot.get('status') or 0
            if snapshot.get('ready') == 'complete' and (snapshot.get('failure') or status == 429 or status >= 500):
                self.page_loading = False
                return 'rejected', None
            return 'waiting', None
        checked = self.validate_panels(panels)
        if self.page_loading:
            self.page_loading = False
            self.occupied_slots.clear()
        return 'ready', checked

    def current_candidates(self, panels):
        return [candidate for candidate in candidates(panels, self.config)
                if (candidate['date'], candidate['name'], candidate['slot']) not in self.occupied_slots]

    def resume_after_occupied(self, message):
        """Release one rejected slot while keeping this task and browser session."""
        selection = self.submission
        key = (selection['date'], selection['name'], selection['slot'])
        self.occupied_slots.add(key)
        self.submission = None
        self.report('SCANNING', f"{selection['name']} {selection['slot']} 已约满；已确认提示，"
                    '跳过该场次，继续用当前登录查找其他场次。',
                    selection=None, unavailable_selection=selection, school_message=message)
        # The recorded school form has an explicit close control. Do not
        # refresh the page or dismiss unrelated dialogs to move to another court.
        close_buttons = self.driver.find_elements(By.CSS_SELECTOR, '#pay_button input[onclick="closeImg()"]')
        for button in close_buttons:
            if button.is_displayed():
                button.click()
                while not self.stop.is_set() and now() < self.deadline:
                    overlays = self.driver.find_elements(By.ID, 'dialogBg')
                    if not any(overlay.is_displayed() for overlay in overlays):
                        break
                    self.stop.wait(0.05)
                break
        return False

    def prepare(self):
        # A previous run's connection marker is not proof of a current browser.
        (self.runtime / 'connection.json').unlink(missing_ok=True)
        self.report('STARTING', '正在打开学校预约浏览器，请在学校页面登录。')
        options = webdriver.ChromeOptions()
        options.add_argument('--window-size=1200,900')
        options.page_load_strategy = 'none'
        # Keep alerts visible so our explicit confirmation loop can drain them.
        options.unhandled_prompt_behavior = 'ignore'
        # Avoid optional Selenium Manager usage telemetry.
        os.environ['SE_AVOID_STATS'] = 'true'
        self.driver = webdriver.Chrome(options=options)
        self.driver.set_script_timeout(12)
        self.driver.get(self.config['booking_url'])
        self.report('WAITING_LOGIN', f'请在新开的 Chrome 学校页面登录；本次扫描 {self.config["target_date"]} {self.release:%H:%M}–{self.deadline:%H:%M}。')
        redirected_after_login = False
        while not self.stop.is_set():
            if now() >= self.deadline:
                raise Halt('已超过本次任务截止时间。')
            url = self.driver.current_url
            if urlsplit(url).hostname == 'book.neu.edu.cn':
                if not venue_request_url(url, self.config['booking_url']):
                    if not redirected_after_login:
                        redirected_after_login = True
                        self.publish('正在打开场馆页面，等待学校响应。')
                        self.driver.get(self.config['booking_url'])
                    self.stop.wait(0.5)
                    continue
                panels = self.check_target_page()
                if panels:
                    if self.config.get('auto_accept_terms'):
                        from school_confirmation import authorized_terms_match, terms_fingerprint
                        terms = self.driver.find_element(By.ID, 'pay_button').get_attribute('textContent')
                        if not authorized_terms_match(terms or '', self.config):
                            self.report('AWAITING_AGREEMENT', '请在助手窗口阅读当前学校条款，并选择是否授权自动勾选。')
                            if not terms or not self.approve_terms or not self.approve_terms(terms, self.stop):
                                self.config['auto_accept_terms'] = False
                                self.config['approved_terms_sha256'] = ''
                                self.publish('本次采用手动勾选条款。')
                            else:
                                self.config['approved_terms_sha256'] = terms_fingerprint(terms)
                                self.publish('本次已授权自动勾选当前条款；内容变化时暂停。')
                    courts = '全部场地' if not self.config['court_numbers'] else '、'.join(
                        f'{number}号' for number in self.config['court_numbers'])
                    self.report('ARMED', f'已启用 {self.config["target_date"]} {self.release:%H:%M}–{self.deadline:%H:%M} 扫描，'
                                f'打球时段 {self.config["play_start"]}–{self.config["play_end"]}，{courts}，最多一场。')
                    self.publish('到设定时间查询场馆页面，等待响应；无合适场次时自动重新查询。')
                    if self.config.get('auto_accept_terms'):
                        self.publish('当前学校条款已核对；根据你的明确授权，预约时会自动勾选，付款仍由你手动完成。')
                    (self.runtime / 'connection.json').write_text(json.dumps({
                        'debugger_address': self.driver.capabilities.get('goog:chromeOptions', {}).get('debuggerAddress'),
                        'pid': os.getpid()}, indent=2), encoding='utf-8')
                    return
            self.stop.wait(2)

    def wait_until_release(self):
        while not self.stop.is_set() and now() < self.release:
            remaining = (self.release - now()).total_seconds()
            self.stop.wait(min(max(remaining, 0.01), 0.25))

    def submit(self, candidate):
        # Revalidate all selection constraints immediately before a write.
        if self.stop.is_set() or not self.release <= now() < self.deadline:
            raise Halt('任务未在允许的提交时间内。')
        panels = self.check_target_page()
        if panels is None:
            raise Halt('提交前登录失效。')
        exact = next((c for c in self.current_candidates(panels)
                      if c['index'] == candidate['index'] and c['label'] == candidate['label']), None)
        if exact is None:
            return False
        index = exact['index']
        if not str(index).isdigit():
            raise Halt('场地表单编号异常。')
        expand = self.driver.find_element(By.ID, index)
        if '展开预约' in expand.text:
            expand.click()
        # Fill the verified current form in one browser operation, preserving
        # input/change events and refusing missing or mismatched fields.
        if self.driver.execute_script(FORM_FILL_SCRIPT, index, exact['form_slot'], self.config['companions']) is not True:
            raise Halt('场地表单或同行人输入框发生变化，请核对页面。')
        if self.stop.is_set():
            raise Halt('用户停止了任务。')
        self.submission = {key: exact[key] for key in ['name', 'date', 'slot', 'is_free', 'estimated_price_yuan']}
        self.submission['index'] = index
        self.submission['form_slot'] = exact['form_slot']
        description = '免费' if exact['is_free'] else f"预计{exact['estimated_price_yuan']:g}元，待手动支付"
        self.report('SUBMITTING', f"正在尝试 {exact['name']} {exact['slot']}（{description}）。", selection=self.submission)
        button = self.driver.find_element(By.XPATH,
            f"//input[@value='提交预约信息' and @onclick='showWarn({index})']")
        from creation_watch import ValidationWatch
        watch = ValidationWatch(self.driver)
        if not watch.install():
            raise Halt('无法观察学校校验请求，请核对页面。')
        snapshot = None
        while not self.stop.is_set() and now() < self.deadline:
            snapshot = watch.snapshot()
            if not snapshot:
                raise Halt('无法观察学校校验请求，请核对页面。')
            if not snapshot.get('pending') and not snapshot.get('active'):
                break
            self.stop.wait(0.1)
        if self.stop.is_set() or now() >= self.deadline:
            raise Halt('任务已停止或到达截止时间，未提交校验。')
        self.validation_watch = watch
        self.validation_sequence = snapshot['sequence'] + 1
        self.validation_retry = False
        if self.stop.is_set() or now() >= self.deadline:
            raise Halt('任务已停止或到达截止时间，未提交校验。')
        button.click()
        return self.observe_submission()

    def observe_submission(self):
        from school_confirmation import finish_if_verified
        return finish_if_verified(self)

    def wait_for_next_query(self, seconds):
        remaining = (self.deadline - now()).total_seconds()
        self.stop.wait(max(0, min(seconds, remaining)))

    def scan(self):
        login_notified = False
        while not self.stop.is_set() and now() < self.deadline:
            if urlsplit(self.driver.current_url).hostname != 'pass.neu.edu.cn':
                break
            if not login_notified:
                self.report('WAITING_LOGIN', '学校需要重新登录，请在浏览器完成登录；程序会继续等待。')
                self.alert()
                login_notified = True
            self.wait_for_next_query(self.config['poll_seconds'])
        if not self.stop.is_set() and now() < self.deadline:
            self.start_page_request()
        last_state = None
        empty_reported = False
        next_request_at = None
        busy_attempts = 0
        requery_seconds = self.config.get('requery_seconds', 10)
        while not self.stop.is_set() and now() < self.deadline:
            if self.submission is not None:
                self.report('NEEDS_REVIEW', '上一场次的提交结果尚未核实，已暂停重新查询；请先核对学校订单。',
                            selection=self.submission)
                self.alert()
                return
            if self.refresh_requested.is_set() and not self.page_loading and self.submission is None:
                self.start_page_request()
                last_state = None
                empty_reported = False
                next_request_at = None
            if self.state == 'WAITING_RETRY' and not self.page_loading:
                if urlsplit(self.driver.current_url).hostname == 'pass.neu.edu.cn':
                    next_request_at = None
                    last_state = 'login'
                    self.report('WAITING_LOGIN', '学校需要重新登录，请在浏览器完成登录；程序会继续等待。')
                    self.alert()
                    continue
                if next_request_at is not None and monotonic() >= next_request_at and self.submission is None:
                    if self.stop.is_set() or now() >= self.deadline:
                        break
                    self.start_page_request()
                    last_state = None
                    empty_reported = False
                    next_request_at = None
                    continue
                delay = self.config['poll_seconds']
                if next_request_at is not None:
                    delay = min(delay, max(0, next_request_at - monotonic()))
                self.wait_for_next_query(delay)
                continue
            status, panels = self.read_availability()
            if status != last_state:
                if status == 'login':
                    next_request_at = None
                    self.report('WAITING_LOGIN', '学校需要重新登录，请在浏览器完成登录；程序会继续等待。')
                    self.alert()
                elif status == 'rejected':
                    busy_attempts += 1
                    delay = min(max(120, requery_seconds), requery_seconds * 2 ** min(busy_attempts - 1, 10))
                    next_request_at = monotonic() + delay
                    self.report('WAITING_RETRY', f'学校页面返回繁忙或网络错误；等待{delay:g}秒后自动重新查询。')
                elif status == 'ready':
                    busy_attempts = 0
                    next_request_at = None
                    self.report('SCANNING', '学校页面已返回，正在检查当前场次。')
                elif status == 'waiting':
                    next_request_at = None
                last_state = status
                empty_reported = False
            if status == 'ready':
                available = self.current_candidates(panels)
                if self.stop.is_set() or now() >= self.deadline:
                    break
                if available:
                    next_request_at = None
                    if self.submit(available[0]):
                        return
                    if self.validation_retry:
                        self.wait_for_next_query(self.config.get('confirmation_retry_seconds', 0.5))
                        self.validation_retry = False
                    last_state = None
                    empty_reported = False
                    continue
                if not empty_reported:
                    next_request_at = monotonic() + requery_seconds
                    self.report('SCANNING', f'当前页面没有符合条件的场次；等待{requery_seconds:g}秒后自动重新查询。', candidate_count=0)
                    empty_reported = True
                if next_request_at is not None and monotonic() >= next_request_at and not self.page_loading:
                    if self.stop.is_set() or now() >= self.deadline:
                        break
                    self.start_page_request()
                    last_state = None
                    empty_reported = False
                    next_request_at = None
                    continue
            delay = self.config['poll_seconds']
            if next_request_at is not None:
                delay = min(delay, max(0, next_request_at - monotonic()))
            self.wait_for_next_query(delay)
        if not self.stop.is_set():
            self.report('EXPIRED', '本次任务已到截止时间，未确认预约成功。')
            self.alert()

    def run(self):
        try:
            # Keep Windows awake only while this process is running.
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
            self.prepare()
            if not self.stop.is_set():
                self.wait_until_release()
            if not self.stop.is_set():
                self.scan()
            if self.stop.is_set():
                message = ('任务已停止；之前的提交结果可能尚未返回，请在学校页面核对订单。'
                           if self.submission else '任务已停止，不再提交。')
                self.report('STOPPED', message)
        except (Halt, ValueError) as error:
            self.report('NEEDS_REVIEW', str(error))
            self.alert()
        except SessionNotCreatedException:
            # Avoid persisting exception payloads that may include credentials or signed URLs.
            LOGGER.error('Browser startup failed: SessionNotCreatedException (Chrome session was not created)')
            self.report('FAILED', '无法启动Chrome。请确认已安装并更新Chrome，且首次使用时可联网下载匹配驱动。')
            self.alert()
        except Exception as error:
            LOGGER.error('Runner failed: %s', type(error).__name__)
            self.report('FAILED', f'程序遇到异常（{type(error).__name__}），已停止；详见本机日志。')
            self.alert()
        finally:
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
        # Keep the visible browser open for the user to inspect the final result.
        while not self.stop.wait(0.5):
            pass
        if self.driver:
            try:
                self.driver.quit()
            except WebDriverException:
                pass
        (self.runtime / 'connection.json').unlink(missing_ok=True)
