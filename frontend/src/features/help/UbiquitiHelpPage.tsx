import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { Card, PageHeader } from "../../components/ui";
import { api } from "../../lib/api";
import type { ServerInfo } from "../../lib/types";
import { CopyBlock } from "../clients/ClientsPage";
import { serverAddress } from "../mikrotik/routeros";
import { Code, Note, Step } from "./parts";

const link = "text-brand-600 hover:underline dark:text-brand-400";

export default function UbiquitiHelpPage() {
  const q = useQuery({ queryKey: ["server-info"], queryFn: () => api.get<ServerInfo>("/server/info") });
  const address = serverAddress(q.data?.net_host);

  return (
    <div className="space-y-4">
      <PageHeader
        title="Ubiquiti (airOS): backup e restauração"
        subtitle="O H2NODE Backup entra por SSH em cada rádio, copia o system.cfg, valida, cifra e guarda cada versão."
      />

      <Card className="space-y-5 p-5">
        <h2 className="text-base font-bold">Como funciona</h2>
        <p className="text-sm">
          O rádio não envia nada: o serviço <Code>puller</Code> do servidor conecta por SSH no intervalo configurado, roda{" "}
          <Code>cat /tmp/system.cfg</Code> e cifra a saída na memória com a chave pública. É o mesmo arquivo que o botão{" "}
          <b>Download</b> de <i>System → Configuration Management</i> baixa (ex.: <Code>XW-F09FC2E4ECE1.cfg</Code>), então
          serve para restaurar pela interface web. Nada fica em claro no disco do servidor.
        </p>
        <Note>
          A chave SSH de cada rádio é fixada na primeira coleta bem-sucedida. Se ela mudar depois (rádio trocado, reset de
          fábrica, firmware regravado), a coleta para antes de mandar a senha e o painel pede para você aceitar a nova chave.
        </Note>
      </Card>

      <Card className="space-y-5 p-5">
        <h2 className="text-base font-bold">Criar o backup</h2>

        <Step n={1} title="Ative o SSH no rádio">
          <p>
            Na interface web do rádio, em <b>Services → SSH Server</b>, marque <i>Enable</i>, confira a porta (padrão 22) e deixe{" "}
            <i>Password Authentication</i> ligado. Clique em <b>Change</b> e depois em <b>Apply</b>.
          </p>
          <Note tone="warn">
            Se o rádio tem filtro de acesso à gerência (firewall ou <i>Management Network</i> restrita), libere o IP do servidor{" "}
            <Code>{address}</Code>. Se o servidor chega ao rádio por NAT, libere o IP do NAT.
          </Note>
        </Step>

        <Step n={2} title="Crie o usuário de acesso no painel">
          <p>
            Em <Link className={link} to="/ubiquiti/credentials">Ubiquiti → Usuário de acesso</Link>, crie uma credencial com o
            usuário <b>administrador</b> do airOS (ex.: <Code>ubnt</Code>) e a senha dele. A conta <i>somente leitura</i> do airOS
            não entra por SSH. A senha fica cifrada no servidor e não volta para a tela. Rádios com usuários ou senhas diferentes:
            crie uma credencial para cada grupo.
          </p>
        </Step>

        <Step n={3} title="Cadastre os rádios">
          <p>
            Em <Link className={link} to="/ubiquiti">Ubiquiti → Hosts</Link>, use <b>Novo Ubiquiti</b> (nome, IP, porta se for
            diferente da credencial, intervalo de coleta) ou <b>Importar lista</b>, com um host por linha:
          </p>
          <CopyBlock
            label="Lista"
            text={"10.0.0.10 PTP-Torre-A\n10.0.0.11:2222 PTP-Torre-B\n# linhas com # são ignoradas\n10.0.0.12"}
          />
          <p>
            A primeira coleta sai em até 30 segundos. Depois, uma a cada intervalo (padrão 24 h). No servidor não há porta para
            abrir: a conexão sai dele para o rádio.
          </p>
        </Step>

        <Step n={4} title="Confira">
          <p>
            A versão aparece em <Link className={link} to="/ubiquiti/backups">Ubiquiti → Backups</Link> com <b>sucesso</b> e{" "}
            <b>verificado</b>. Use <b>Coletar agora</b> para repetir na hora. Se falhar, a mensagem aparece na lista de hosts e em{" "}
            <Code>docker compose logs -f puller</Code>:
          </p>
          <ul className="list-disc space-y-1 pl-5 text-sm">
            <li><i>sem conexão / tempo esgotado</i>: rota, filtro de gerência ou SSH desligado (passo 1).</li>
            <li><i>usuário ou senha recusados</i>: senha diferente ou conta somente leitura (passo 2).</li>
            <li><i>erro SSH</i>: firmware airOS muito antigo, com algoritmos SSH que o servidor não aceita. Atualize o firmware.</li>
            <li><i>não parece um system.cfg do airOS</i>: o rádio respondeu outra coisa (não é airOS, ou o arquivo não existe).</li>
            <li><i>a chave de host SSH mudou</i>: veja a nota acima. Aceite só se souber por que mudou.</li>
          </ul>
        </Step>
      </Card>

      <Card className="space-y-5 p-5">
        <h2 className="text-base font-bold">Restaurar uma configuração</h2>

        <Step n={1} title="Baixe e decifre">
          <p>
            Em Backups, abra a versão e clique em <b>Baixar</b>: o arquivo <Code>&lt;equipamento&gt;.cfg</Code> sai decifrado
            (ver <Link className={link} to="/help/decrypt">Baixar e decifrar</Link>). É texto <Code>chave=valor</Code>: dá para
            conferir SSID, IPs e frequência antes de aplicar.
          </p>
        </Step>

        <Step n={2} title="Envie pela interface web">
          <p>
            No rádio, em <b>System → Configuration Management</b>, escolha o arquivo em <i>Upload Configuration</i>, clique em{" "}
            <b>Upload</b> e depois em <b>Apply</b>. O rádio grava e reinicia com a configuração do backup.
          </p>
        </Step>

        <Step n={3} title="Ou envie por SSH">
          <CopyBlock
            label="No seu computador"
            text={"scp PTP-Torre-A.cfg ubnt@<ip-do-radio>:/tmp/system.cfg\nssh ubnt@<ip-do-radio> 'cfgmtd -w -p /etc/ && reboot'"}
          />
          <p>
            O <Code>cfgmtd -w</Code> grava o <Code>/tmp/system.cfg</Code> na flash. Sem ele, a configuração se perde no próximo
            reinício.
          </p>
          <Note tone="warn">
            Faça com acesso alternativo ao rádio ou fora de horário: um IP ou SSID errado derruba o enlace. O arquivo leva a senha
            (em hash) dos usuários do backup: depois de restaurar, entre com a senha da época do backup. Restaure só em rádio do
            mesmo modelo e família de firmware (ex.: XW em XW, airOS 6 em airOS 6).
          </Note>
        </Step>

        <Step n={4} title="Apague o arquivo em claro">
          <p>O .cfg tem a chave do Wi-Fi (WPA) e outras senhas. Remova-o do seu computador depois de restaurar.</p>
        </Step>
      </Card>
    </div>
  );
}
