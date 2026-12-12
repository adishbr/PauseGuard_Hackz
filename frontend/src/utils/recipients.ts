import { beneficiaries } from '../../mocks/scenarios.ts'

export interface RecipientCatalogEntry {
  id: string
  displayName: string
  category: string
}

export const DEMO_RECIPIENT_DIRECTORY: Record<string, RecipientCatalogEntry> = {
  merchant_familiar: {
    id: 'merchant_familiar',
    displayName: beneficiaries.merchant_familiar,
    category: 'cafe_food',
  },
  supplier_new: {
    id: 'supplier_new',
    displayName: beneficiaries.supplier_new,
    category: 'commercial_supplier',
  },
  recipient_flagged: {
    id: 'recipient_flagged',
    displayName: beneficiaries.recipient_flagged,
    category: 'flagged_entity',
  },
  trusted_merchant_01: {
    id: 'trusted_merchant_01',
    displayName: 'Trusted Local Merchant',
    category: 'retail',
  },
  ben_demo_cedar_cafe: {
    id: 'ben_demo_cedar_cafe',
    displayName: 'Cedar Campus Café',
    category: 'cafe_food',
  },
  ben_demo_campus_mess: {
    id: 'ben_demo_campus_mess',
    displayName: 'Vidya Bhavan Canteen',
    category: 'canteen',
  },
  ben_demo_namma_metro: {
    id: 'ben_demo_namma_metro',
    displayName: 'Metro Transit SmartCard',
    category: 'transit',
  },
  ben_demo_campus_prints: {
    id: 'ben_demo_campus_prints',
    displayName: 'Scholar Copy & Stationery',
    category: 'stationery',
  },
  ben_demo_elm_landlord: {
    id: 'ben_demo_elm_landlord',
    displayName: 'Elm Residency Rentals',
    category: 'housing_rent',
  },
  ben_demo_freshmart_groceries: {
    id: 'ben_demo_freshmart_groceries',
    displayName: 'FreshMart Supermarket',
    category: 'groceries',
  },
  ben_demo_bescom_utility: {
    id: 'ben_demo_bescom_utility',
    displayName: 'City Power & Electricity',
    category: 'utilities',
  },
  ben_demo_fiber_net: {
    id: 'ben_demo_fiber_net',
    displayName: 'MetroFiber Broadband',
    category: 'utilities',
  },
  ben_demo_apollo_pharmacy: {
    id: 'ben_demo_apollo_pharmacy',
    displayName: 'GreenCross Pharmacy',
    category: 'healthcare',
  },
  ben_demo_kaveri_looms_supplier: {
    id: 'ben_demo_kaveri_looms_supplier',
    displayName: 'Kaveri Looms Wholesale',
    category: 'commercial_supplier',
  },
  ben_demo_deccan_freight: {
    id: 'ben_demo_deccan_freight',
    displayName: 'Deccan Cargo & Logistics',
    category: 'logistics',
  },
  ben_demo_indigo_dyes: {
    id: 'ben_demo_indigo_dyes',
    displayName: 'Indigo Textile Dyes Pvt',
    category: 'commercial_supplier',
  },
  ben_demo_packright_boxes: {
    id: 'ben_demo_packright_boxes',
    displayName: 'PackRight Corrugated Supply',
    category: 'packaging',
  },
  ben_demo_nilgiris_mart: {
    id: 'ben_demo_nilgiris_mart',
    displayName: 'Nilgiris Neighborhood Mart',
    category: 'groceries',
  },
  ben_demo_udupi_darshini: {
    id: 'ben_demo_udupi_darshini',
    displayName: 'Udupi Sagar Darshini',
    category: 'dining',
  },
  ben_demo_highway_fuel: {
    id: 'ben_demo_highway_fuel',
    displayName: 'Dakshin Petro Station',
    category: 'fuel',
  },
  ben_demo_family_sister: {
    id: 'ben_demo_family_sister',
    displayName: 'Anitha K (Family)',
    category: 'personal_transfer',
  },
  ben_demo_laptop_repair_hub: {
    id: 'ben_demo_laptop_repair_hub',
    displayName: 'Precision Laptop Service Center',
    category: 'electronics_service',
  },
  ben_demo_appliance_plaza: {
    id: 'ben_demo_appliance_plaza',
    displayName: 'SouthStar Home Appliances',
    category: 'electronics_retail',
  },
  ben_demo_verification_desk_99: {
    id: 'ben_demo_verification_desk_99',
    displayName: 'Compliance Clearance Desk 99',
    category: 'unverified_individual',
  },
  ben_demo_split_collector_01: {
    id: 'ben_demo_split_collector_01',
    displayName: 'QuickCash Transfer Desk',
    category: 'unverified_individual',
  },
  ben_synth_feeder_hub_01: {
    id: 'ben_synth_feeder_hub_01',
    displayName: 'Rapid Trade Aggregator 01',
    category: 'unverified_aggregator',
  },
  ben_synth_relay_node_02: {
    id: 'ben_synth_relay_node_02',
    displayName: 'Transit Clearing Account 02',
    category: 'unverified_intermediary',
  },
  ben_scam_001: {
    id: 'ben_scam_001',
    displayName: 'Metro Fast Clearance',
    category: 'flagged_entity',
  },
  ben_mule_992: {
    id: 'ben_mule_992',
    displayName: 'Apex Mule Account 992',
    category: 'flagged_entity',
  },
  ben_fraud_881: {
    id: 'ben_fraud_881',
    displayName: 'Global KYC Desk 881',
    category: 'flagged_entity',
  },
  ben_suspect_404: {
    id: 'ben_suspect_404',
    displayName: 'Unverified Collector 404',
    category: 'flagged_entity',
  },
  ben_ring_777: {
    id: 'ben_ring_777',
    displayName: 'Ring Aggregator 777',
    category: 'flagged_entity',
  },
}

export function resolveRecipientDisplayName(
  beneficiaryId: string,
  serverDisplayName?: string | null,
): string {
  if (typeof serverDisplayName === 'string' && serverDisplayName.trim()) {
    return serverDisplayName.trim()
  }
  const cleaned = (beneficiaryId || '').trim()
  if (!cleaned) return 'Unknown Recipient'
  const entry = DEMO_RECIPIENT_DIRECTORY[cleaned]
  if (entry) return entry.displayName
  for (const prefix of ['ben_demo_', 'ben_synth_', 'ben_']) {
    if (cleaned.startsWith(prefix) && cleaned.length > prefix.length) {
      const words = cleaned
        .slice(prefix.length)
        .replace(/-/g, '_')
        .split('_')
        .filter(Boolean)
      if (words.length > 0) {
        return words
          .map((w) => (/^\d+$/.test(w) ? w : w.charAt(0).toUpperCase() + w.slice(1)))
          .join(' ')
      }
    }
  }
  return cleaned
}

export function recipientInitials(displayName: string): string {
  const words = displayName
    .trim()
    .split(/\s+/)
    .filter((w) => /[A-Za-z0-9]/.test(w))
  const [first, second] = words
  if (!first) return 'PG'
  if (!second) return first.slice(0, 2).toUpperCase()
  return (first.charAt(0) + second.charAt(0)).toUpperCase()
}

export interface DemoPayerPersonaOption {
  identityTag: 'salaried' | 'student' | 'small_business' | 'ordinary_personal' | 'cold_start' | 'primary'
  name: string
  contact: string
  summary: string
}

export const DEMO_PAYER_PERSONAS: readonly DemoPayerPersonaOption[] = [
  {
    identityTag: 'salaried',
    name: 'Karthik Rao — Salaried',
    contact: 'karthik.salaried@pauseguard.test',
    summary: '90-day rent, grocery & utility history (₹2.5L pool)',
  },
  {
    identityTag: 'student',
    name: 'Meera Nair — Student',
    contact: 'meera.student@pauseguard.test',
    summary: '90-day café, canteen & metro history (₹25k pool)',
  },
  {
    identityTag: 'small_business',
    name: 'Kavya Textiles — Small Business',
    contact: 'kavya.business@pauseguard.test',
    summary: '90-day supplier & logistics payouts (₹25L pool)',
  },
  {
    identityTag: 'ordinary_personal',
    name: 'Arjun Kulkarni — Personal',
    contact: 'arjun.personal@pauseguard.test',
    summary: '90-day everyday & family transfers (₹2L pool)',
  },
  {
    identityTag: 'cold_start',
    name: 'New Payer — Cold Start',
    contact: 'new.payer@pauseguard.test',
    summary: 'Zero prior payments (empty history)',
  },
  {
    identityTag: 'primary',
    name: 'Asha Demo — Clean Sandbox',
    contact: 'asha@pauseguard.test',
    summary: 'Standard two-window sandbox payer (₹10L pool)',
  },
] as const
