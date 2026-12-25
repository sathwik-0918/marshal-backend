module.exports = async function readML(res) {
  const raw = await res.text();
  try { return JSON.parse(raw); } catch {
    console.error(`[ml ${res.status}] ${raw.slice(0, 300)}`);
    return { success: false, error: 'The planning service crashed. Check its terminal.' };
  }
};
