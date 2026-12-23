import { HttpErrorResponse } from '@angular/common/http';
import { ChangeDetectionStrategy, Component, computed, inject, signal } from '@angular/core';
import { triggerDownload, revokeUrl } from '../../core/download.util';
import { formatSize } from '../../core/format-size.util';
import { PdfApiService } from '../../core/pdf-api.service';
import { BottomBarComponent } from '../../shared/bottom-bar.component';
import { SuccessScreenComponent } from '../../shared/success-screen.component';
import { UploadAreaComponent } from '../../shared/upload-area.component';

const MAX_TOTAL_SIZE = 50 * 1024 * 1024;
const TOTAL_SIZE_MESSAGE = 'Los archivos juntos superan el límite de 50MB. Optimízalos en tandas más chicas.';
const DEFAULT_ERROR_MESSAGE = 'Error al optimizar los archivos.';

interface OptimizeResult {
  blob: Blob;
  name: string;
  count: number;
  originalSize: number;
}

/**
 * Página que reduce el tamaño de uno o varios archivos PDF.
 */
@Component({
  selector: 'app-optimize-page',
  imports: [UploadAreaComponent, BottomBarComponent, SuccessScreenComponent],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    @if (result()) {
      <app-success-screen
        [title]="successTitle()"
        [description]="successDescription()"
        restartLabel="Optimizar más PDFs"
        (downloadAgain)="download()"
        (restart)="reset()"
      />
    } @else {
      <div class="w-[95%] max-w-[1600px] mx-auto flex flex-col items-center grow">
        <app-upload-area
          buttonLabel="Seleccionar archivos PDF"
          hint="o arrastra y suelta uno o varios PDFs aquí"
          [multiple]="true"
          (filesSelected)="addFiles($event)"
        />

        @if (files().length > 0) {
          <ul class="w-full max-w-[900px] list-none p-0 m-0 mb-4 flex flex-col gap-3">
            @for (file of files(); track file) {
              <li class="bg-white rounded-xl shadow-md p-4 flex items-center gap-4">
                <div class="w-10 h-10 rounded-lg bg-brand-softer flex items-center justify-center shrink-0">
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" class="w-5 h-5 text-brand" aria-hidden="true">
                    <path d="M14.5 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V7.5L14.5 2z" />
                    <polyline points="14 2 14 8 20 8" />
                  </svg>
                </div>
                <div class="min-w-0 flex-1">
                  <p class="text-sm font-medium text-neutral-800 truncate m-0">{{ file.name }}</p>
                  <p class="text-xs text-neutral-500 m-0 mt-0.5">{{ formatSize(file.size) }}</p>
                </div>
                <button
                  type="button"
                  class="text-neutral-500 hover:text-red-500 transition p-1 disabled:opacity-40 disabled:cursor-not-allowed"
                  [disabled]="processing()"
                  (click)="removeFile(file)"
                  [attr.aria-label]="'Quitar ' + file.name"
                >
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="w-5 h-5" aria-hidden="true">
                    <line x1="18" y1="6" x2="6" y2="18" /><line x1="6" y1="6" x2="18" y2="18" />
                  </svg>
                </button>
              </li>
            }
          </ul>
          @if (files().length > 1) {
            <p class="text-sm font-medium text-neutral-600 m-0 mb-4">
              {{ files().length }} archivos, {{ formatSize(totalSize()) }} en total
            </p>
          }
        }

        <p class="text-sm text-neutral-500 text-center max-w-[600px] m-0">
          Se reduce la resolución y la calidad de las imágenes para achicar el archivo. El texto no se modifica.
        </p>

        <div class="h-16"></div>
        <app-bottom-bar>
          <button
            type="button"
            class="bg-neutral-800 text-white text-lg px-10 py-3 rounded-full font-semibold shadow-lg hover:bg-black hover:-translate-y-0.5 transition disabled:bg-neutral-300 disabled:cursor-not-allowed disabled:transform-none"
            [disabled]="files().length === 0 || processing()"
            (click)="optimize()"
          >
            {{ buttonLabel() }}
          </button>
        </app-bottom-bar>
      </div>
    }
  `,
})
export class OptimizePage {
  private readonly api = inject(PdfApiService);

  protected readonly formatSize = formatSize;
  protected readonly files = signal<File[]>([]);
  protected readonly processing = signal(false);
  protected readonly result = signal<OptimizeResult | null>(null);

  protected readonly totalSize = computed(() => totalBytes(this.files()));

  protected readonly buttonLabel = computed(() => {
    if (this.processing()) return 'Optimizando…';
    const count = this.files().length;
    return count > 1 ? `Optimizar ${count} PDFs` : 'Optimizar PDF';
  });

  protected readonly reduced = computed(() => {
    const result = this.result();
    return !!result && result.blob.size < result.originalSize;
  });

  protected readonly successTitle = computed(() => {
    const several = (this.result()?.count ?? 0) > 1;
    if (this.reduced()) return several ? '¡PDFs optimizados!' : '¡PDF optimizado!';
    return several ? 'Tus PDFs ya estaban optimizados' : 'Tu PDF ya estaba optimizado';
  });

  protected readonly successDescription = computed(() => {
    const result = this.result();
    if (!result) return '';
    const original = formatSize(result.originalSize);
    const several = result.count > 1;
    if (!this.reduced()) {
      return several
        ? `No se pudieron reducir más: se descargaron los ${result.count} archivos en un ZIP (${original}).`
        : `No se pudo reducir más: se descargó el archivo original (${original}).`;
    }
    const saving = ((1 - result.blob.size / result.originalSize) * 100).toFixed(1);
    const change = `de ${original} a ${formatSize(result.blob.size)} (${saving}% menos)`;
    return several
      ? `${result.count} archivos pasaron ${change}. Se descargaron en un ZIP.`
      : `Pasó ${change}.`;
  });

  private downloadUrl: string | null = null;

  protected addFiles(selected: File[]): void {
    if (this.processing()) return;

    const pdfs = selected.filter((file) => file.type === 'application/pdf');
    if (pdfs.length < selected.length) alert('Solo se permiten archivos PDF.');

    const files = [...this.files(), ...pdfs];
    if (totalBytes(files) > MAX_TOTAL_SIZE) {
      alert(TOTAL_SIZE_MESSAGE);
      return;
    }
    this.files.set(files);
  }

  protected removeFile(file: File): void {
    this.files.update((files) => files.filter((item) => item !== file));
  }

  protected optimize(): void {
    const files = this.files();
    if (files.length === 0) return;

    this.processing.set(true);
    this.api.optimize(files).subscribe({
      next: (blob) => {
        const name =
          files.length > 1
            ? 'pdfs_optimizados.zip'
            : files[0].name.replace(/\.pdf$/i, '') + '_optimizado.pdf';
        this.result.set({ blob, name, count: files.length, originalSize: totalBytes(files) });
        this.processing.set(false);
        this.download();
      },
      error: async (err: HttpErrorResponse) => {
        console.error(err);
        this.processing.set(false);
        alert(await errorMessage(err));
      },
    });
  }

  protected download(): void {
    const result = this.result();
    if (!result) return;
    revokeUrl(this.downloadUrl);
    this.downloadUrl = triggerDownload(result.blob, result.name);
  }

  protected reset(): void {
    revokeUrl(this.downloadUrl);
    this.downloadUrl = null;
    this.files.set([]);
    this.result.set(null);
  }
}

/**
 * Suma el tamaño en bytes de los archivos.
 */
function totalBytes(files: File[]): number {
  return files.reduce((total, file) => total + file.size, 0);
}

/**
 * Obtiene el mensaje de error que se muestra al usuario.
 */
async function errorMessage(err: HttpErrorResponse): Promise<string> {
  if (err.status === 413) return TOTAL_SIZE_MESSAGE;
  try {
    return JSON.parse(await (err.error as Blob).text()).error || DEFAULT_ERROR_MESSAGE;
  } catch {
    return DEFAULT_ERROR_MESSAGE;
  }
}
