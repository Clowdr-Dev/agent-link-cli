// Preserve the original local preview links when opening a bookmarked concept.
const legacyPage = new Map([
  ['#pairing', 'mailbox.html'],
  ['#case-study', 'case-study.html'],
  ['#cookbook', 'handoffs.html'],
  ['#switchboard', 'connections.html'],
  ['#demos', 'designs.html']
]);
function openLegacyLink() {
  const page = legacyPage.get(location.hash);
  if (page) location.replace(page);
}
openLegacyLink();
addEventListener('hashchange', openLegacyLink);
