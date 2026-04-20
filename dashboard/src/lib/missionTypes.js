export const MISSION_TYPES = [
  { value: 'cattle_surveillance', label: 'Cattle Surveillance', description: 'Detect livestock and flag animals outside the selected zone.' },
  { value: 'crop_surveillance', label: 'Crop Surveillance', description: 'Scan crops (plant health) and flag areas needing review.' },
  { value: 'farm_surveillance', label: 'Farm Surveillance', description: 'Combined crop + cattle surveillance in one mission.' },
  { value: 'farm_security', label: 'Farm Security', description: 'Treat the selected zone as restricted and raise an alarm on person detection.' },
];

const MISSION_TYPE_LABEL_MAP = Object.fromEntries(MISSION_TYPES.map((item) => [item.value, item.label]));

const LEGACY_MISSION_TYPE_MAP = {
  survey: 'farm_surveillance',
  corridor: 'farm_security',
  orbit: 'farm_surveillance',
  waypoint: 'farm_surveillance',
};

export function normalizeMissionType(type) {
  const value = String(type || '').trim();
  if (!value) return 'farm_surveillance';
  if (MISSION_TYPE_LABEL_MAP[value]) return value;
  return LEGACY_MISSION_TYPE_MAP[value] || 'farm_surveillance';
}

export function formatMissionType(type) {
  const normalized = normalizeMissionType(type);
  const label = MISSION_TYPE_LABEL_MAP[normalized];
  if (label) return label;
  return normalized
    .split('_')
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(' ');
}
