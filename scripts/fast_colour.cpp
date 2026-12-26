// Planar 10-bit, limited range BT.709. Input is packed BGR8.
#include <algorithm>
#include <cmath>
#include <cstdint>
extern "C" void convert(const uint8_t* src, uint16_t* dst, int w,int h,
 const float* lin,const float* gamma,const float* m,const float* gain, int compress){
 auto cb=dst+w*h, cr=cb+w*h/4;
 for(int y=0;y<h;y+=2) for(int x=0;x<w;x+=2){
    float u=0,v=0;
    for(int j=0;j<2;j++) for(int i=0;i<2;i++){
        int k=(y+j)*w+x+i;
        auto p=src+3*k;
        float a=lin[p[2]], b=lin[p[1]], c=lin[p[0]];
        auto channel=[&](int q){
            float z=m[q]*a+m[q+1]*b+m[q+2]*c;
            if(compress && z>.9f) z=.9f+.1f*(z-.9f)/(z-.8f);
            if(gain) z*=gain[k];
            return gamma[int(std::clamp(z*65535.f,0.f,65535.f))];
        };
        float R=channel(0),G=channel(3),B=channel(6);
        float Y=.2126f*R+.7152f*G+.0722f*B;
        dst[k]=uint16_t(64.5f+876*Y);
        u+=(B-Y)*.53890925f;
        v+=(R-Y)*.63500127f;
    }
    int t=(y/2)*(w/2)+x/2;
    cb[t]=uint16_t(512.5f+224*u);
    cr[t]=uint16_t(512.5f+224*v);
 }
}
