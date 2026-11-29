// Extract only recognized values from bounded, visible billing sections.
function billingParse(provider) {
  const norm = s => s.replace(/\s+/g, ' ').trim();
  // Labels may carry a trailing info glyph ("Creditsⓘ"), so compare the head
  // and allow only decoration after it.
  const isLabel = (e, text) => {
    const value = norm(e.textContent);
    if (value.slice(0, text.length).toLowerCase() !== text.toLowerCase()) return false;
    return /^[\s\u00a0ⓘℹ?*·•]*$/.test(value.slice(text.length));
  };
  const visible = e => {
    for (let n = e; n; n = n.parentElement) {
      const s = getComputedStyle(n);
      if (s.display === 'none' || s.visibility !== 'visible' || Number(s.opacity) === 0) return false;
    }
    return !!e.getClientRects().length;
  };
  const all = Array.from(document.querySelectorAll('body *')).filter(visible);
  const passive = e => !e.closest('button, a, input, select, textarea, [role="button"], [role="switch"], [role="tab"]');
  // Prefer the innermost element matching a complete validated value, so that
  // nested currency markup is supported without counting ancestors twice.
  const matching = (scope, re) => all.filter(e => scope.contains(e) && passive(e) && re.test(norm(e.textContent)) &&
    !Array.from(e.children).some(c => visible(c) && re.test(norm(c.textContent))));
  const label = text => all.filter(e => passive(e) && isLabel(e, text) &&
    !Array.from(e.children).some(c => visible(c) && isLabel(c, text)));
  const boundary = e => e.matches('section, article, main, [role="region"], [data-card]');
  const fieldNames = ['credits', 'credit balance', 'weekly limit'];
  const otherFieldName = e => fieldNames.some(name => isLabel(e, name));
  function local(anchor, re, conflict) {
    let box = anchor.parentElement;
    for (let i = 0; box && i < 5 && box !== document.body; i++, box = box.parentElement) {
      const fields = all.filter(e => box.contains(e) && passive(e) && otherFieldName(e) &&
        !Array.from(e.children).some(c => visible(c) && otherFieldName(c)));
      if (fields.some(e => e !== anchor && !e.contains(anchor) && !anchor.contains(e))) return null;
      const values = matching(box, re);
      if (values.length) {
        if (values.length !== 1) return null;
        if (conflict && matching(box, conflict).some(e => e !== values[0] && !e.contains(values[0]) && !values[0].contains(e))) return null;
        return norm(values[0].textContent).match(re);
      }
      if (boundary(box)) break;
    }
    return null;
  }
  function field(name, re, conflict) {
    const anchors = label(name);
    return anchors.length === 1 ? local(anchors[0], re, conflict) : null;
  }
  // Some cards merge the label and value into one block ("Weekly limit99% left").
  // Anchor on the innermost element whose text starts with the label.
  const looseLabel = text => all.filter(e => passive(e) && norm(e.textContent).toLowerCase().startsWith(text.toLowerCase()) &&
    !Array.from(e.children).some(c => visible(c) && norm(c.textContent).toLowerCase().startsWith(text.toLowerCase())));
  function fieldLoose(name, re, conflict) {
    const anchors = looseLabel(name);
    return anchors.length === 1 ? local(anchors[0], re, conflict) : null;
  }
  const money = /^\$\s*((?:0|[1-9]\d*|[1-9]\d{0,2}(?:,\d{3})+)(?:\.\d{1,2})?)(?:\s*USD)?$/i;
  const balance = field(provider === 'honcho' ? 'CREDIT BALANCE' : 'Credits', money, money);
  if (!balance) return [];
  const result = [{label:'Credit balance', value:balance[1].replace(/,/g,''), unit:'USD'}];
  if (provider === 'opendesign') {
    const quota = fieldLoose('Weekly limit', /^(100(?:\.0+)?|[1-9]?\d(?:\.\d+)?)% left$/i, /%/);
    if (quota) result.push({label:'Weekly quota remaining', value:quota[1], unit:'%'});
    const reset = fieldLoose('Weekly limit', /^Resets in ((?:\d+[dhm]\s*){1,3})$/i);
    if (reset) result.push({label:'Remaining reset duration', value:reset[1].trim(), unit:''});
    const ends = all.filter(e => passive(e) && /^This period ends on (January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, \d{4}\.?$/i.test(norm(e.textContent)) &&
      !Array.from(e.children).some(c => visible(c) && /^This period ends on /i.test(norm(c.textContent))));
    if (ends.length === 1) {
      const date = norm(ends[0].textContent).match(/^This period ends on ((?:January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, \d{4})\.?$/i);
      const plan = local(ends[0], /^(Plus|Pro|Free|Basic|Team|Business|Enterprise)$/i);
      if (plan) result.push({label:'Plan', value:plan[1], unit:''});
      result.push({label:'End date', value:date[1], unit:''});
    }
  }
  return result;
}
if (typeof module !== 'undefined') module.exports = billingParse;
