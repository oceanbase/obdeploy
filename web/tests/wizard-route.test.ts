import { getWizardRoute } from '../src/utils/wizardRoute';

jest.mock('@umijs/max', () => ({
  matchPath: jest.requireActual('react-router-dom').matchPath,
}));

describe('wizard routes', () => {
  test.each([
    ['/updateWelcome', ''],
    ['/updatewelcome', ''],
    ['/updateWelcome/', ''],
    ['/update%57elcome', ''],
    ['/UPDATEWELCOME/', '?source=link'],
  ])('recognizes the upgrade welcome page at %s%s', (pathname, search) => {
    expect(getWizardRoute({ pathname, search })).toEqual({
      isWelcome: true,
      isUpgrade: true,
    });
  });

  test.each([
    ['/', '', true, false],
    ['/guide', '', false, false],
    ['/guide', '?update', false, true],
    ['/updateOcp', '', false, true],
    ['/updateOms', '?step=2', false, true],
    ['/obdeploy', '', false, false],
    ['/omsScaleOut', '', false, false],
    ['/update%invalid', '', false, false],
  ] as const)('sets the header mode for %s%s', (pathname, search, isWelcome, isUpgrade) => {
    expect(getWizardRoute({ pathname, search })).toEqual({ isWelcome, isUpgrade });
  });
});
