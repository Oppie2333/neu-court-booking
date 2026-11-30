"""Inspect the visible venue page without sending background requests."""
import re
from urllib.parse import urlsplit


SESSION_PATH_SUFFIX = r';jsessionid=[A-Za-z0-9._-]+'


def venue_request_url(current_url, booking_url):
    """Match the venue and retain its URL session without extra parameters."""
    current, target = urlsplit(current_url), urlsplit(booking_url)
    if current.scheme != target.scheme or current.netloc.lower() not in (target.netloc, target.netloc + ':443'):
        return None
    if not current.path.startswith(target.path):
        return None
    suffix = current.path[len(target.path):]
    if suffix and not re.fullmatch(SESSION_PATH_SUFFIX, suffix):
        return None
    return booking_url + suffix


PANEL_EXTRACTOR = """root => Array.from(root.querySelectorAll('div.selectList.sectionNotes')).map(p => ({
  name: (p.querySelector('h2')?.childNodes[0]?.textContent || '').trim(),
  date: (p.querySelector('.DayDiv p')?.textContent || '').trim(),
  index: p.querySelector('p.open_up')?.id,
  slots: Array.from(p.querySelectorAll('.TimeDiv li')).map(li => li.textContent.trim())
}))"""

PANEL_SCRIPT = 'return (' + PANEL_EXTRACTOR + ')(document);'

FORM_FILL_SCRIPT = r"""
const index = String(arguments[0]), slot = arguments[1], people = arguments[2];
const trigger = document.getElementById('trigger' + index);
const panel = trigger?.closest('div.selectList.sectionNotes');
if (!panel || !Array.isArray(people) || people.length < 1 || people.length > 5) return false;
const fields = [];
for (let i = 0; i < 5; i++) {
  const name = document.getElementById('name' + index + i);
  const number = document.getElementById('no' + index + i);
  if ((!name || !number) && i < people.length) return false;
  if ((!name) !== (!number)) return false;
  if (name && (!panel.contains(name) || !panel.contains(number) ||
      name.disabled || number.disabled || name.readOnly || number.readOnly)) return false;
  if (name) fields.push([name, number, people[i] || {name:'', id:''}]);
}
trigger.textContent = slot;
const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
for (const [name, number, person] of fields) {
  for (const [field, value] of [[name, person.name], [number, person.id]]) {
    setter.call(field, value);
    field.dispatchEvent(new Event('input', {bubbles:true}));
    field.dispatchEvent(new Event('change', {bubbles:true}));
  }
}
return trigger.textContent === slot && fields.every(([name, number, person]) =>
  name.value === person.name && number.value === person.id);
"""

PAGE_SNAPSHOT_SCRIPT = """
const extract = """ + PANEL_EXTRACTOR + """;
const entry = performance.getEntriesByType('navigation')[0];
const text = (document.body?.innerText || '').slice(0, 3000);
return {previous: window.__neuOldDocument === arguments[0],
        ready: document.readyState, panels: extract(document),
        status: entry?.responseStatus || 0,
        failure: /系统繁忙|服务繁忙|网络异常|访问频繁|请求过于频繁/.test(text)};
"""
