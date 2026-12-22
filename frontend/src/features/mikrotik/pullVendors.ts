/** Fabricantes que o H2NODE Backup coleta por SSH: cada um tem Hosts, Backups e Usuário de acesso. */
export type PullVendor = "mikrotik" | "ubiquiti";

export const PULL_VENDORS: Record<
  PullVendor,
  { label: string; base: string; slugPrefix: string; subtitle: string; backupsSubtitle: string; placeholder: string }
> = {
  mikrotik: {
    label: "MikroTik",
    base: "/mikrotik",
    slugPrefix: "mk",
    subtitle: "O H2NODE Backup entra por SSH em cada MikroTik, exporta a configuração (/export), cifra e guarda",
    backupsSubtitle: "Configurações exportadas dos MikroTik e o resultado da verificação",
    placeholder: "10.0.0.1 RB-Core\n10.0.0.2:2202 RB-POP-Centro\n10.0.0.3",
  },
  ubiquiti: {
    label: "Ubiquiti",
    base: "/ubiquiti",
    slugPrefix: "ubnt",
    subtitle:
      "O H2NODE Backup entra por SSH em cada rádio airOS, copia o /tmp/system.cfg (o mesmo arquivo do backup da interface web), cifra e guarda",
    backupsSubtitle: "Configurações (system.cfg) copiadas dos rádios Ubiquiti e o resultado da verificação",
    placeholder: "10.0.0.10 PTP-Torre-A\n10.0.0.11:2222 PTP-Torre-B\n10.0.0.12",
  },
};
