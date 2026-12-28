import { matchPath } from '@umijs/max';

export function getWizardRoute(location: { pathname: string; search: string }) {
  // React Router decodes the pathname before matching routes, but matchPath does not.
  let pathname = location.pathname;
  try {
    pathname = decodeURI(pathname);
  } catch {
    // Keep malformed escape sequences literal, as the router does.
  }
  const matches = (path: string) => matchPath(path, pathname) !== null;
  const upgradeWelcome = matches('/updateWelcome');

  return {
    isWelcome: upgradeWelcome || matches('/'),
    isUpgrade:
      upgradeWelcome ||
      matches('/updateOcp') ||
      matches('/updateOms') ||
      (matches('/guide') && location.search === '?update'),
  };
}
