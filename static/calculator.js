const form = document.querySelector("#cost-calculator");
const output = id => document.getElementById(id);
const money = new Intl.NumberFormat("en-US", {style:"currency", currency:"USD"});
function parseMinor(value, max) {
  const parts = value.trim().match(/^(\d{1,9})(?:\.(\d{1,2}))?$/);
  if (!parts) throw new Error("Invalid decimal");
  const amount = BigInt(parts[1]) * 100n + BigInt((parts[2] || "").padEnd(2, "0"));
  if (amount > max) throw new Error("Amount too large");
  return amount;
}
function update() {
  let volume, count, current, proposed;
  try {
    const fields = form.elements;
    volume = parseMinor(fields.volume.value, 10000000000n);
    if (!/^\d{1,7}$/.test(fields.count.value.trim())) throw new Error("Invalid count");
    count = BigInt(fields.count.value.trim());
    if (!volume || !count) throw new Error("Zero volume");
    current = (volume * parseMinor(fields.current.value, 10000n) + 5000n) / 10000n +
      count * parseMinor(fields.fixed.value, 10000n);
    proposed = (volume * parseMinor(fields.proposed.value, 10000n) + 5000n) / 10000n +
      count * parseMinor(fields.new_fixed.value, 10000n);
  } catch {
    output("calc-error").hidden = false;
    form.querySelector(".cost-result").hidden = true;
    return;
  }
  output("calc-error").hidden = true;
  form.querySelector(".cost-result").hidden = false;
  const savings = current - proposed;
  const format = value => money.format(Number(value) / 100);
  output("current-cost").textContent = format(current);
  output("new-cost").textContent = format(proposed);
  output("savings-label").textContent = savings < 0n ? "Estimated monthly increase" : "Estimated monthly savings";
  output("monthly").textContent = format(savings < 0n ? -savings : savings);
  output("annual").textContent = format((savings < 0n ? -savings : savings) * 12n) + " annually";
  const max = Math.max(1, Number(current), Number(proposed));
  for (const [id, value] of [["current-bar", current], ["proposed-bar", proposed]]) {
    output(id).max = max;
    output(id).value = Number(value);
  }
}
form.addEventListener("input", update);
form.addEventListener("submit", event => { event.preventDefault(); update(); });
