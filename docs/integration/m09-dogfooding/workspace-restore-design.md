# Diseño de preparación y restauración segura

## Política

La ubicación del enlace debe estar dentro de una raíz real verificada. Su texto
se conserva literalmente, sea interno, externo, roto, encadenado, circular o
Unicode. Ninguna operación privilegiada resuelve, abre, lee, copia, modifica o
elimina el destino. Un enlace no puede sustituir la raíz ni un componente de
directorio recorrido.

El recorrido partirá de un descriptor de la raíz abierto con
`O_DIRECTORY|O_NOFOLLOW`. Cada entrada se observará con operaciones relativas a
descriptor y `follow_symlinks=False`; los directorios se abrirán con
`O_DIRECTORY|O_NOFOLLOW` y se comprobarán dispositivo e inode. `lchown` o su
equivalente relativo actuará sobre el enlace. Archivos y directorios regulares
recibirán dueño y modo sin seguimiento.

Se rechazarán de forma explícita:

- componentes intermedios que cambien o sean symlinks;
- cruces de dispositivo/puntos de montaje;
- hardlinks (`st_nlink > 1`) salvo que una futura prueba de confinamiento sea
  atómica y completa;
- FIFO, sockets, dispositivos y tipos desconocidos;
- sustituciones concurrentes o identidades inconsistentes.

Python/Linux ofrecen `dir_fd`, `os.stat(..., follow_symlinks=False)`,
`os.chown(..., follow_symlinks=False)`, `O_NOFOLLOW` y `O_DIRECTORY`; M09.1
verificará disponibilidad en las plataformas Debian soportadas y fallará de
forma segura si falta una primitiva necesaria.

## Restauraciones parciales

La operación tendrá una identidad correlacionada con ejecución y workspace,
estado `PENDING/RUNNING/SUCCEEDED/FAILED` y fase/diagnóstico redactados. Será
idempotente: repetirla vuelve a aplicar el estado final deseado a todo el árbol,
sin depender de qué prefijo se modificó antes. Nunca se reanuda una ejecución
del proveedor. Antes de consolidar se exige restore `SUCCEEDED` y se vuelve a
validar Git y fencing.

## Matriz de pruebas M09.1

Se usarán workspaces y centinelas descartables para enlaces internos,
absolutos/relativos externos, cadenas, rotos, ciclos, directorios, Unicode y un
`venv` real. También se cubrirán sustituciones concurrentes de archivo y
directorio, componentes intermedios, hardlinks, archivos especiales, cruces de
dispositivo cuando el entorno lo permita y fallos parciales. Contenido, dueño,
modo, dispositivo e inode de cada centinela externo deben permanecer idénticos.

La prueba de hardlinks/archivos especiales iniciada durante M09.0 quedó limitada
por los controles del entorno de ejecución antes de producir evidencia; no se
declara superada y permanece como requisito de M09.1.
