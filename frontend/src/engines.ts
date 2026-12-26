export const engineNames: Record<string, string> = {
  kmic: 'Kmic',
  'kmic-moe': 'Kmic MoE',
  pxa: 'PXA',
  qr0n: 'qr0n',
  strata: 'Strata',
  scream: 'Scream P100',
  'scream-512k': 'Scream P100 512K',
  'scream-q4e': 'Scream Q4E 768K',
  'scream-m5n': 'Scream M5N 256K',
  'scream-mg': 'Scream MG 1M',
  'scream-ds41': 'Scream DS4 512K',
  everflow: 'Everflow Music Generator (ACE-Step)',
  'scream-two-agent': 'Scream P100 Two Agents (Queued 256K)',
  'scream-two-agent-simultaneous': 'Scream P100 Two Agents (Simultaneous 256K)',
  'scream-worker-pool': 'Scream P100 Orchestrator + Worker Pool',
  inkling: 'Inkling 2 Mini',
};

export type ServingProfile = {
  alias: string;
  quantization: string;
  context: number;
  max_output: number;
  reasoning: boolean;
  vision: boolean;
  generation_slots?: number;
  conversation_cache_mib?: number;
  client_default_thinking?: boolean;
};
