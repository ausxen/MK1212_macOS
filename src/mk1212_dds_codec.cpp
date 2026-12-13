// Standalone BC1/BC2/BC3 resize and mip helper. No game data is embedded.
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <new>
#include <vector>

namespace {
struct Pixel { uint8_t r, g, b, a; };
uint16_t read16(const uint8_t* p) { return uint16_t(p[0] | (uint16_t(p[1]) << 8)); }
void put16(uint8_t* p, uint16_t v) { p[0] = uint8_t(v); p[1] = uint8_t(v >> 8); }
uint64_t readbits(const uint8_t* p, int n) { uint64_t v=0; for (int i=0;i<n;i++) v |= uint64_t(p[i]) << (8*i); return v; }
void putbits(uint8_t* p, int n, uint64_t v) { for (int i=0;i<n;i++) p[i]=uint8_t(v >> (8*i)); }
Pixel from565(uint16_t v) { int r=(v>>11)&31,g=(v>>5)&63,b=v&31; return {uint8_t((r<<3)|(r>>2)),uint8_t((g<<2)|(g>>4)),uint8_t((b<<3)|(b>>2)),255}; }
uint16_t to565(Pixel p) { return uint16_t(((p.r*31+127)/255)<<11 | ((p.g*63+127)/255)<<5 | ((p.b*31+127)/255)); }
void palette(uint16_t c0, uint16_t c1, bool bc1, Pixel* p) {
 p[0]=from565(c0); p[1]=from565(c1);
 auto mix=[](Pixel a, Pixel b, int x, int y, int d) { return Pixel{uint8_t((x*a.r+y*b.r)/d),uint8_t((x*a.g+y*b.g)/d),uint8_t((x*a.b+y*b.b)/d),255}; };
 if (!bc1 || c0>c1) { p[2]=mix(p[0],p[1],2,1,3); p[3]=mix(p[0],p[1],1,2,3); }
 else { p[2]=mix(p[0],p[1],1,1,2); p[3]={0,0,0,0}; }
}
void alpha_palette(uint8_t a, uint8_t b, uint8_t* p) {
 p[0]=a; p[1]=b;
 if(a>b) for(int i=1;i<=6;i++) p[i+1]=uint8_t(((7-i)*a+i*b)/7);
 else { for(int i=1;i<=4;i++) p[i+1]=uint8_t(((5-i)*a+i*b)/5); p[6]=0; p[7]=255; }
}
void decode_block(const uint8_t* b, int fmt, Pixel* out) {
 const uint8_t* c=b+(fmt==1?0:8); Pixel pal[4]; palette(read16(c),read16(c+2),fmt==1,pal);
 uint32_t ci=uint32_t(readbits(c+4,4)); uint64_t ai=fmt==3?readbits(b+2,6):fmt==2?readbits(b,8):0;
 uint8_t ap[8]={}; if(fmt==3) alpha_palette(b[0],b[1],ap);
 for(int i=0;i<16;i++) { out[i]=pal[(ci>>(2*i))&3]; if(fmt==2) out[i].a=uint8_t(((ai>>(4*i))&15)*17); if(fmt==3) out[i].a=ap[(ai>>(3*i))&7]; }
}
void encode_block(const Pixel* in, int fmt, uint8_t* b) {
 bool transparent=false, found=false; Pixel lo{255,255,255,255},hi{0,0,0,255};
 for(int i=0;i<16;i++) { Pixel p=in[i]; if(fmt==1 && p.a<128) { transparent=true; continue; } found=true;
  lo.r=std::min(lo.r,p.r);lo.g=std::min(lo.g,p.g);lo.b=std::min(lo.b,p.b);
  hi.r=std::max(hi.r,p.r);hi.g=std::max(hi.g,p.g);hi.b=std::max(hi.b,p.b); }
 if(!found) lo=hi=Pixel{0,0,0,255};
 // Select endpoints from the actual colors when channels move in opposite
 // directions (e.g. red and blue would otherwise both become purple).
 int range[3]={hi.r-lo.r,hi.g-lo.g,hi.b-lo.b};
 int axis=int(std::max_element(range,range+3)-range);
 auto channel=[axis](Pixel p){return axis==0?p.r:axis==1?p.g:p.b;};
 if(found && range[axis]>0) {
  Pixel first=hi,last=lo;
  for(int i=0;i<16;i++) {
   if(fmt==1 && in[i].a<128) continue;
   if(channel(in[i])<channel(first)) first=in[i];
   if(channel(in[i])>channel(last)) last=in[i];
  }
  lo=first; hi=last;
 }
 uint16_t low=to565(lo),high=to565(hi); if(low>high) std::swap(low,high);
 uint16_t c0=high,c1=low;
 if(fmt==1 && transparent) { c0=low;c1=high; }
 else if(c0==c1 && fmt==1) { if(c0<65535) c0++; else c1--; }
 uint8_t* c=b+(fmt==1?0:8); put16(c,c0);put16(c+2,c1); Pixel pal[4];palette(c0,c1,fmt==1,pal);uint32_t indices=0;
 for(int i=0;i<16;i++) { int best=0,dist=0x7fffffff; if(fmt==1 && transparent && in[i].a<128) best=3; else {
  int count=(fmt==1 && transparent)?3:4;for(int j=0;j<count;j++) { int r=int(in[i].r)-pal[j].r,g=int(in[i].g)-pal[j].g,bl=int(in[i].b)-pal[j].b; int d=r*r+g*g+bl*bl;if(d<dist){dist=d;best=j;} } }
  indices|=uint32_t(best)<<(2*i); } putbits(c+4,4,indices);
 if(fmt==2) { uint64_t a=0;for(int i=0;i<16;i++) a|=uint64_t((in[i].a*15+127)/255)<<(4*i);putbits(b,8,a); }
 if(fmt==3) { uint8_t mn=255,mx=0;for(int i=0;i<16;i++){mn=std::min(mn,in[i].a);mx=std::max(mx,in[i].a);}b[0]=mx;b[1]=mn;uint8_t ap[8];alpha_palette(mx,mn,ap);uint64_t a=0;
  for(int i=0;i<16;i++){int best=0,dist=256;for(int j=0;j<8;j++){int d=std::abs(int(in[i].a)-ap[j]);if(d<dist){dist=d;best=j;}}a|=uint64_t(best)<<(3*i);}putbits(b+2,6,a); }
}
}

// fmt: 1=DXT1, 2=DXT3, 3=DXT5, 4=RGBA, 5=BGRA.
// Output dimensions and exact buffer sizes are checked by the Python caller.
extern "C" int mk1212_dds_convert(const uint8_t* src, int sw, int sh, int srcfmt,
                                   uint8_t* dst, int dw, int dh, int dstfmt) {
 if(!src || !dst || sw<1 || sh<1 || dw<1 || dh<1 || sw>16384 || sh>16384 || dw>16384 || dh>16384 || srcfmt<1 || srcfmt>5 || dstfmt<1 || dstfmt>5) return 1;
 try {
  // Four-color BC1 blocks are already valid BC2/BC3 color blocks.
  // Three-color blocks require decoding because palette index 3 differs.
  if(srcfmt==1 && (dstfmt==2 || dstfmt==3) && sw==dw && sh==dh) {
   size_t blocks=size_t((sw+3)/4)*((sh+3)/4);
   for(size_t i=0;i<blocks;i++) {
    const auto* in=src+8*i;
    auto* out=dst+16*i;
    if(read16(in)>read16(in+2)) {
     std::memset(out,255,8);
     std::memcpy(out+8,in,8);
    } else {
     Pixel pixels[16];
     decode_block(in,1,pixels);
     encode_block(pixels,dstfmt,out);
    }
   }
   return 0;
  }
  std::vector<Pixel> image(size_t(sw)*size_t(sh));
  if(srcfmt>=4) { std::memcpy(image.data(),src,image.size()*4); if(srcfmt==5) for(auto& p:image) std::swap(p.r,p.b); }
  else { int bs=srcfmt==1?8:16, bw=(sw+3)/4,bh=(sh+3)/4; for(int by=0;by<bh;by++) for(int bx=0;bx<bw;bx++) { Pixel p[16];decode_block(src+(size_t(by)*bw+bx)*bs,srcfmt,p);for(int y=0;y<4;y++) for(int x=0;x<4;x++) if(bx*4+x<sw && by*4+y<sh) image[size_t(by*4+y)*sw+bx*4+x]=p[y*4+x]; } }
  auto sample=[&](int x,int y)->Pixel { // Bilinear sampling, including proper edge clamp.
   double fx=(double(x)+0.5)*sw/dw-0.5, fy=(double(y)+0.5)*sh/dh-0.5;
   int x0=int(std::floor(fx)), y0=int(std::floor(fy)); double tx=fx-x0,ty=fy-y0;
   int xa=std::clamp(x0,0,sw-1),xb=std::clamp(x0+1,0,sw-1),ya=std::clamp(y0,0,sh-1),yb=std::clamp(y0+1,0,sh-1);
   Pixel a=image[size_t(ya)*sw+xa],b=image[size_t(ya)*sw+xb],c=image[size_t(yb)*sw+xa],d=image[size_t(yb)*sw+xb],out;
   auto mix=[&](int p,int q,int r,int s){return uint8_t(std::clamp(int(std::lround((1-ty)*((1-tx)*p+tx*q)+ty*((1-tx)*r+tx*s))),0,255));};
   out.r=mix(a.r,b.r,c.r,d.r);out.g=mix(a.g,b.g,c.g,d.g);out.b=mix(a.b,b.b,c.b,d.b);out.a=mix(a.a,b.a,c.a,d.a);return out; };
  if(dstfmt>=4) { for(int y=0;y<dh;y++)for(int x=0;x<dw;x++){Pixel p=sample(x,y);if(dstfmt==5)std::swap(p.r,p.b);std::memcpy(dst+(size_t(y)*dw+x)*4,&p,4);} }
  else { int bs=dstfmt==1?8:16,bw=(dw+3)/4,bh=(dh+3)/4;for(int by=0;by<bh;by++)for(int bx=0;bx<bw;bx++){Pixel p[16];for(int y=0;y<4;y++)for(int x=0;x<4;x++)p[y*4+x]=sample(std::min(dw-1,bx*4+x),std::min(dh-1,by*4+y));encode_block(p,dstfmt,dst+(size_t(by)*bw+bx)*bs);} }
  return 0;
 } catch(const std::bad_alloc&) { return 2; } catch(...) { return 3; }
}

extern "C" int mk1212_dds_resize(const uint8_t* src, int sw, int sh, int fmt,
                                  uint8_t* dst, int dw, int dh) {
 return mk1212_dds_convert(src, sw, sh, fmt, dst, dw, dh, fmt);
}

// BC1 cutouts can represent a binary mask, but not graded opacity.
// Ignore padding texels on the right and bottom of non-aligned images.
extern "C" int mk1212_dds_alpha_mask(const uint8_t* src, size_t length, int w, int h, int fmt) {
 if (!src || w<1 || h<1 || w>16384 || h>16384 || (fmt!=2 && fmt!=3)) return -1;
 const int bw=(w+3)/4, bh=(h+3)/4;
 if (length!=size_t(bw)*bh*16) return -1;
 int mask=0;
 for (int y=0;y<bh;y++) for (int x=0;x<bw;x++) {
  Pixel pixels[16];
  decode_block(src+(size_t(y)*bw+x)*16,fmt,pixels);
  for (int j=0;j<std::min(4,h-y*4);j++) for (int i=0;i<std::min(4,w-x*4);i++) {
   auto alpha=pixels[j*4+i].a;
   if (alpha!=0 && alpha!=255) return 0;
   mask |= alpha==0 ? 1 : 2;
  }
 }
 return mask;
}
