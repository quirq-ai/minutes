// Signing in on a server. Clerk shows the form and knows the person; Minutes then starts its own session.
(async () => {
  const box = document.querySelector('#sign-in'), message = document.querySelector('#message');
  if (!document.querySelector('[data-clerk-publishable-key]')) return; // not set up yet: the page says why
  const leaving = new URLSearchParams(location.search).has('out'); // before Clerk loads, because it edits the address
  // A link to a recording keeps its address through the sign-in. Clerk uses the same part of it for its own steps.
  if (location.hash.startsWith('#/r/')) {
    sessionStorage.back = location.hash;
    history.replaceState(null, '', '/login');
  }

  function say(text, label, run) {
    const button = document.createElement('button');
    button.textContent = label;
    button.onclick = run;
    message.replaceChildren(text, button);
  }

  const look = {
    variables: {
      colorBackground: '#141416', colorForeground: '#f4f3f0', colorMutedForeground: '#a3a39e', colorNeutral: '#f4f3f0',
      colorPrimary: '#f4f3f0', colorPrimaryForeground: '#000000', colorInput: '#1c1c1f', colorInputForeground: '#f4f3f0',
      colorDanger: '#e87979', colorRing: '#f4f3f0', borderRadius: '10px', fontFamily: 'Geist, system-ui, sans-serif',
    },
    elements: { rootBox: { width: '100%' }, cardBox: { width: '100%', boxShadow: 'none', border: '1px solid #2a2a2d' } },
  };
  try {
    await Clerk.load({ ui: { ClerkUI: window.__internal_ClerkUICtor }, signInUrl: '/login', signUpUrl: '/login', telemetry: false });
  } catch (e) {
    console.error(e);
    return say('The sign-in form couldn’t be loaded. Check your connection, and turn off any blocker for this page.', 'Try again', () => location.reload());
  }
  const leave = () => Clerk.signOut({ redirectUrl: '/login' });
  if (leaving) {
    history.replaceState(null, '', '/login');
    if (Clerk.session) return leave();
  }

  let entering = false;
  async function enter() {
    if (entering || Clerk.session?.status !== 'active') return;
    entering = true;
    let r;
    try {
      const token = await Clerk.session.getToken();
      r = await fetch('/login', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ token }) });
    } catch { /* offline: the same as no answer */ }
    if (r?.ok) {
      const back = sessionStorage.back || '';
      sessionStorage.removeItem('back');
      return location.replace(`/${back}`);
    }
    const text = (await r?.json().catch(() => null))?.error || 'Can’t reach Minutes. Check your connection.';
    if (r?.status === 403) say(text, 'Use another account', leave); else say(text, 'Try again', () => location.reload());
  }
  Clerk.addListener(enter);
  await enter();
  if (!entering) {
    Clerk.mountSignIn(box, { withSignUp: true, routing: 'hash', forceRedirectUrl: '/login', signUpForceRedirectUrl: '/login', appearance: look });
  }
})();
