# JVM Troubleshooting Lab

Analisador de **thread dumps** e **GC logs** da JVM em Python 3, usando
**somente a biblioteca padrão** — sem dependências, sem instalação de pacotes,
roda em qualquer máquina com Python 3.11+ durante um plantão.

Por **Emerson Sales** — SRE/middleware, trabalho com servidores de aplicação
Java (JBoss do legado ao atual), tuning de JVM e troubleshooting de produção.

## O problema real de plantão

Aplicação Java lenta ou travada, fila crescendo, e a primeira pergunta é
sempre a mesma: **é deadlock, contenção de lock, pool saturado ou GC?**
As evidências para responder já existem — thread dump (`jstack`/`jcmd`) e
GC log — mas ler centenas de threads e milhares de linhas de GC no olho,
de madrugada, é lento e propenso a erro.

Este projeto transforma essas evidências em um relatório curto, em Markdown
ou JSON, com o achado, a evidência e próximos passos genéricos de
investigação:

- **Thread dump**: estados das threads, **deadlocks detectados por ciclo no
  grafo de espera de locks** (monitores e `ReentrantLock`), grupos de
  threads bloqueadas esperando o mesmo lock (com o dono do lock e o stack
  dele), pools inferidos pelo nome com heurística de saturação declarada e
  stacks repetidas.
- **GC log**: pausas (média, p50, p95, máxima), frequência, **Full GC** com
  causa, heap antes/depois, tendência do heap pós-GC e **throughput
  estimado — declarado como estimativa**, com a fórmula no relatório.
- **Comparação de dois dumps**: threads presas no mesmo stack
  RUNNABLE/BLOCKED entre capturas (suspeita de travamento), separadas das
  threads idle de pool em WAITING; threads novas/desaparecidas e mudanças
  de estado.

## Arquitetura

```mermaid
flowchart LR
    subgraph entrada["Evidências da JVM"]
        TD["Thread dump<br/>(jstack / jcmd Thread.print)"]
        GC["GC log<br/>(Unified Logging ou formato clássico)"]
    end
    subgraph lab["jvm_lab (stdlib apenas)"]
        P1["threaddump.py<br/>parser + grafo wait-for"]
        P2["gclog.py<br/>parser + estatísticas"]
        R["report.py<br/>Markdown / JSON + próximos passos"]
        CLI["cli.py<br/>python -m jvm_lab"]
    end
    TD --> P1 --> R
    GC --> P2 --> R
    CLI --> P1
    CLI --> P2
    R --> OUT["Relatório para o incidente<br/>(stdout ou arquivo)"]
```

Os parsers são tolerantes a ruído: linhas desconhecidas são ignoradas, e
arquivo sem nenhuma thread/evento reconhecível gera erro explícito
(código de saída 2) em vez de relatório vazio fingindo sucesso.

## Uso

Capturando as evidências na JVM (exemplos genéricos):

```bash
# Thread dump (duas capturas com alguns segundos de intervalo ajudam no compare)
jcmd <pid> Thread.print > dump-1.txt
sleep 10
jcmd <pid> Thread.print > dump-2.txt
# ou: jstack <pid> > dump-1.txt

# GC log (JDK 9+, Unified Logging) — flag de subida da JVM:
#   -Xlog:gc*:file=gc.log:time,uptime:filecount=5,filesize=20M
```

Analisando:

```bash
# Thread dump: deadlock, contenção, pools, stacks repetidas
python -m jvm_lab threaddump dump-1.txt

# Mesmo relatório em JSON (para anexar ao incidente ou automatizar)
python -m jvm_lab threaddump dump-1.txt --format json --output relatorio.json

# GC log, com limiar de pausa longa configurável
python -m jvm_lab gclog gc.log --long-pause-ms 200

# Comparar dois dumps: quem ficou preso no mesmo stack?
python -m jvm_lab compare dump-1.txt dump-2.txt

# Códigos de saída úteis em automação/CI:
python -m jvm_lab threaddump dump-1.txt --fail-on-deadlock   # sai 1 se houver deadlock
python -m jvm_lab gclog gc.log --fail-on-full-gc             # sai 1 se houver Full GC
python -m jvm_lab compare dump-1.txt dump-2.txt --fail-on-stuck
```

Formatos de GC log reconhecidos: Unified Logging simplificado
(`GC(n) Pause Young/Mixed/Full ... 96M->24M(512M) 18.420ms`, incluindo
causas como `System.gc()`) e o formato clássico pré-JDK 9 do Parallel/CMS
(`[Full GC (Ergonomics) 200000K->180000K(251392K), 0.8901234 secs]`).

## Saída real de exemplo

As amostras em [`examples/`](examples/) são **sintéticas, rotuladas como
sintéticas nos próprios arquivos** — não são capturas de nenhum sistema
real. A saída abaixo é a saída real da ferramenta sobre a amostra de
thread dump com deadlock (trecho):

```console
$ python -m jvm_lab threaddump examples/thread-dump-deadlock.txt
# Thread dump — examples/thread-dump-deadlock.txt

- Threads: **13**
- Estados: BLOCKED=7, RUNNABLE=1, UNKNOWN=1, WAITING=4
- Deadlocks: **1**

## Deadlock 1

- `order-service-1` (BLOCKED) espera lock `0x00000000c00000b2` (com.exemplo.loja.Estoque) detido por `order-service-2` — topo: `com.exemplo.loja.PedidoService.confirmar(PedidoService.java:88)`
- `order-service-2` (BLOCKED) espera lock `0x00000000c00000a1` (com.exemplo.loja.Pedido) detido por `order-service-1` — topo: `com.exemplo.loja.EstoqueService.reservar(EstoqueService.java:64)`

## Contenção: threads esperando o mesmo lock

- Lock `0x00000000c00000c3` (com.exemplo.loja.CacheCatalogo): **5** esperando, dono `http-nio-8080-exec-1` (RUNNABLE) — topo do dono: `com.exemplo.loja.CacheCatalogo.recarregar(CacheCatalogo.java:120)`
  - Esperando: http-nio-8080-exec-2, http-nio-8080-exec-3, http-nio-8080-exec-4, http-nio-8080-exec-5, http-nio-8080-exec-6

## Pools inferidos pelo nome

| Pool | Tamanho | Ocupadas | % ocupadas | Suspeita de saturação | Estados |
|---|---:|---:|---:|---|---|
| http-nio-8080-exec | 6 | 6 | 100% | sim (heurística) | BLOCKED=5, RUNNABLE=1 |
| worker | 3 | 0 | 0% | não | WAITING=3 |
```

E o resumo do GC log sintético (`python -m jvm_lab gclog examples/gc.log`):

```console
- Eventos de pausa: **15** (Full=2, Mixed=2, Young=11)
- Full GC: **2** (pausa total 1152.771 ms)
- Pausas (ms): total=1636.467, média=109.098, p50=34.208, p95=612.54, máx=612.54
- Throughput estimado: **98.59%** — Estimativa: 1 - (pausa total / janela entre primeiro e último evento). ...
```

## Como interpretar

- **Deadlock** é o achado mais forte: é um ciclo real de espera de locks,
  não heurística. As threads do ciclo não se movem sozinhas; a correção é
  no código (ordem de aquisição de locks), e restart é só mitigação.
- **Contenção** (muitas threads no mesmo lock): olhe primeiro o **dono**
  do lock e o stack dele. Quem espera é sintoma; o gargalo costuma ser o
  trabalho feito dentro da seção crítica.
- **Pool saturado** é **heurística declarada** (≥ 4 threads, ≥ 80%
  RUNNABLE/BLOCKED): pool ocupado pode ser trabalho normal. Correlacione
  com latência de dependências e fila de requisições antes de concluir.
- **Thread presa no compare** (mesmo stack ocupado em dois dumps) é
  suspeita, não prova: confirme com um terceiro dump e com o intervalo
  entre capturas. Thread em WAITING no mesmo stack tende a ser idle.
- **Full GC**: a causa registrada manda na correção (`System.gc()`,
  allocation failure, metadata...). Heap pós-GC subindo de forma
  sustentada é observação para investigar retenção — não é diagnóstico
  de leak por si só.
- **Throughput** aqui é estimativa simples sobre o trecho do log; não
  mede trabalho concorrente do coletor nem pausas fora do trecho.

## Testes e CI

```bash
python -m unittest discover -s tests -v
```

34 testes cobrem: parse de estados/locks, deadlock por monitor e por
`ReentrantLock`, ciclo de 3 threads, falsos positivos evitados
(`Object.wait` e Condition não são deadlock), contenção, pools, stacks
repetidas, comparação de dumps, os dois formatos de GC log, percentis,
throughput com/sem timestamps e códigos de saída da CLI.

O workflow em [`.github/workflows/ci.yml`](.github/workflows/ci.yml) roda
os testes em Python 3.11 e 3.12 e um smoke que gera os relatórios das
amostras sintéticas, publicados como artifact do workflow.

## Limites honestos

- **Não substitui profiler, APM nem heap dump.** É triagem rápida de
  evidência textual; diagnóstico profundo pede ferramentas próprias
  (async-profiler, JFR, MAT etc.) e correlação com métricas da aplicação.
- Parser de thread dump mira o formato HotSpot/OpenJDK (`jstack`/`jcmd`).
  Dumps de outras JVMs ou formatos muito diferentes podem não ser
  reconhecidos — nesse caso a ferramenta erra explicitamente.
- Parser de GC log cobre os formatos comuns citados acima, de forma
  simplificada: não interpreta todas as tags do Unified Logging
  (`gc+heap`, `gc+age`, fases concorrentes detalhadas etc.).
- Comparação casa threads **pelo nome**; pools reutilizam nomes, então
  duas threads diferentes podem ocupar o mesmo nome entre dumps.
- Saturação de pool e tendência de heap são heurísticas/observações
  declaradas no relatório, não provas.
- Amostras em `examples/` são sintéticas e rotuladas; nenhum dado real
  de sistema, empresa ou cliente é usado neste projeto.

## Estrutura

```
jvm_lab/
  threaddump.py   parser de thread dump, grafo wait-for, pools, compare
  gclog.py        parser de GC log (unified + clássico) e estatísticas
  report.py       relatórios Markdown/JSON e próximos passos genéricos
  cli.py          CLI (python -m jvm_lab)
examples/         amostras sintéticas rotuladas
tests/            testes unittest (stdlib)
.github/workflows/ci.yml
```
