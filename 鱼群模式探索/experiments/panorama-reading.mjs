import {compressionTarget} from './panorama-settings.mjs';

export const lengthOf=text=>[...text.replace(/[\p{White_Space}\uFEFF]/gu,'')].length;
export const bodyLength=items=>items.reduce((n,item)=>n+lengthOf(item.sample),0);
export const compressionOf=(individual,panorama)=>1-panorama/individual;

export function previewReading(items,markdown){
  const individual=bodyLength(items),panorama=lengthOf(markdown);
  if(!individual)throw new Error('原件正文没有非空白码点');
  const compression=compressionOf(individual,panorama);
  return {individual,panorama,compression,meetsTarget:compression>=compressionTarget};
}
