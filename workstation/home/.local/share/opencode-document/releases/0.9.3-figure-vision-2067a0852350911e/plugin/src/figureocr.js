// Existing V100 document OCR supplies conservative structure-block geometry.
// No additional detector, recognizer, CPU OCR or dedicated visual model is loaded.
import fs from 'node:fs';
import {remoteEnabled,REMOTE_SOCKET,REMOTE_TOKEN} from './remote.js';
import {DocError} from './util.js';
export const wordGeometryAvailable=()=>remoteEnabled()&&fs.existsSync(REMOTE_SOCKET)&&fs.existsSync(REMOTE_TOKEN);
export const figureOcrAvailable=wordGeometryAvailable; // historical caller name
export const FIGURE_OCR_MAX_PAGES=4;
export async function figureText(){throw new DocError('UNSUPPORTED_FORMAT','Standalone figure OCR is retired; use existing model vision or the full V100 document parser');}
